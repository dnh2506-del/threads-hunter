"""Thư viện 9 cảnh hoạt họa UI (HTML/CSS/JS tự chứa, offline) cho AI Web-Motion Studio v2.

`build_timeline_html(storyboard, durations_ms)` sinh 1 file HTML duy nhất, viewport 720x1280 (stage gốc 360x640 phóng 2x).
Timeline chỉ chạy khi Playwright gọi `window.__startTimeline()`; mỗi cảnh được dựng lại DOM
(reset animation) đúng mili-giây theo mảng thời lượng khớp 100% với audio từng cảnh.
Mọi chữ hiển thị đều đi qua `textContent` nên an toàn trước HTML injection.
"""

from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path
from typing import Any

from PIL import Image

BASE_DIR = Path(__file__).resolve().parent.parent
UPLOADS_DIR = BASE_DIR / "static" / "uploads"

LAYOUTS = (
    "hero_hook",
    "search_typing",
    "social_cards",
    "stats_counter",
    "before_after",
    "phone_mockup",
    "terminal_code",
    "product_showcase",
    "cta_outro",
)

STANDARD_LAYOUTS = tuple(l for l in LAYOUTS if l != "product_showcase")

LAYOUT_LABELS = {
    "hero_hook": "Hero",
    "search_typing": "Search",
    "social_cards": "Social",
    "stats_counter": "Số liệu",
    "before_after": "Trước/Sau",
    "phone_mockup": "Điện thoại",
    "terminal_code": "Terminal",
    "product_showcase": "Sản phẩm",
    "cta_outro": "CTA",
}

OUTRO_STYLES = ("pulse_ring", "minimal_card", "kinetic_banner")

THEMES = ("linear-dark", "cyber-neon", "apple-light", "sunset-glow")
DEFAULT_THEME = "linear-dark"

MODES = ("dark", "light")
GLOW_MODES = ("none", "subtle", "normal")
BACKDROPS = ("flat", "grid", "lined", "watercolor", "starlight", "tech_grid")
CARD_STYLES = ("clean", "glass", "doodle", "pop", "dashed")

VIEWPORT_W, VIEWPORT_H = 720, 1280
DEVICE_SCALE = 1

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_BA_PREFIX_RE = re.compile(
    r"^(?:[\s\-–—•❌✅]*(?:trước|sau|before|after)\s*[:\-–—]+[\s\-–—]*)+",
    re.IGNORECASE | re.UNICODE,
)
_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def strip_before_after_prefix(value: Any) -> str:
    """Loại bỏ tiền tố bị lặp như 'Trước:', 'Sau:', 'Before:', 'After:' ở đầu chuỗi."""
    raw = " ".join(str(value or "").split())
    if not raw:
        return ""
    return _BA_PREFIX_RE.sub("", raw).strip()


def _s(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _valid_hex(value: Any) -> str | None:
    raw = str(value or "").strip()
    if not _HEX_COLOR_RE.match(raw):
        return None
    if len(raw) == 4:
        return "#" + "".join(ch * 2 for ch in raw[1:]).upper()
    return raw.upper()


def _hex_to_rgb(hx: str) -> tuple[int, int, int]:
    h = hx.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _luminance(r: int, g: int, b: int) -> float:
    return (0.299 * r + 0.587 * g + 0.114 * b) / 255.0


def sanitize_custom_colors(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, str] = {}
    for key in ("bg", "accent1", "accent2", "card_bg"):
        hx = _valid_hex(raw.get(key))
        if hx:
            out[key] = hx
    mode = str(raw.get("mode") or "").strip().lower()
    if mode in MODES:
        out["mode"] = mode
    glow = str(raw.get("glow") or "").strip().lower()
    if glow in GLOW_MODES:
        out["glow"] = glow
    backdrop = str(raw.get("backdrop") or "").strip().lower()
    if backdrop in BACKDROPS:
        out["backdrop"] = backdrop
    card_style = str(raw.get("card_style") or "").strip().lower()
    if card_style in CARD_STYLES:
        out["card_style"] = card_style
    return out or None


def _resolve_visual_config(theme: str, custom_colors: dict[str, str] | None) -> dict[str, str]:
    """Đọc 5 tham số thị giác bằng .get() có fallback an toàn, tương thích ngược 100% với video cũ."""
    cc = custom_colors if isinstance(custom_colors, dict) else {}
    bg = cc.get("bg")
    mode = cc.get("mode")
    if mode not in MODES:
        if bg:
            mode = "light" if _luminance(*_hex_to_rgb(bg)) >= 0.55 else "dark"
        else:
            mode = "light" if theme == "apple-light" else "dark"
    glow = cc.get("glow")
    if glow not in GLOW_MODES:
        glow = "normal"
    backdrop = cc.get("backdrop")
    if backdrop not in BACKDROPS:
        backdrop = "flat"
    card_style = cc.get("card_style")
    if card_style not in CARD_STYLES:
        card_style = "glass"
    return {
        "mode": mode,
        "glow": glow,
        "backdrop": backdrop,
        "card_style": card_style,
    }


def _build_custom_color_css(
    theme: str,
    custom_colors: dict[str, str] | None,
    visual: dict[str, str],
) -> str:
    if not custom_colors:
        return ""
    decls: list[str] = []
    bg = custom_colors.get("bg")
    card_bg = custom_colors.get("card_bg")
    ac1 = custom_colors.get("accent1")
    ac2 = custom_colors.get("accent2") or ac1
    is_light = visual.get("mode") == "light"
    theme_is_light = theme == "apple-light"

    eff_bg = bg
    if not eff_bg and is_light != theme_is_light:
        eff_bg = "#FAF9F6" if is_light else "#09090B"

    if is_light:
        decls.extend([
            "--tx:#18181b",
            "--mu:#52525b",
            "--card:rgba(255,255,255,.92)",
            "--cb:rgba(24,24,27,.12)",
            "--card-sh:0 8px 24px rgba(24,24,27,.08),0 1px 3px rgba(24,24,27,.06)",
            "--sub:rgba(255,255,255,.92)",
            "--sub-tx:#18181b",
            "--sub-bd:rgba(24,24,27,.14)",
            "--good:#059669",
            "--bad:#dc2626",
            "--sbar-bg:rgba(24,24,27,.05)",
            "--grid-c:rgba(24,24,27,.075)",
            "--line-c:rgba(24,24,27,.09)",
            "--doodle-ink:rgba(24,24,27,.76)",
            "--doodle-sh:rgba(24,24,27,.14)",
            "--dash-c:rgba(24,24,27,.36)",
        ])
        if eff_bg:
            r, g, b = _hex_to_rgb(eff_bg)
            r2, g2, b2 = min(255, r + 8), min(255, g + 8), min(255, b + 8)
            decls.extend([
                f"--bg:{eff_bg}",
                f"--bg2:#{r2:02X}{g2:02X}{b2:02X}",
            ])
    else:
        decls.extend([
            "--tx:#fafafa",
            "--mu:#a1a1aa",
            "--card:rgba(255,255,255,.07)",
            "--cb:rgba(255,255,255,.14)",
            "--card-sh:0 12px 30px rgba(0,0,0,.32)",
            "--sub-tx:#fafafa",
            "--sub-bd:rgba(255,255,255,.16)",
            "--sbar-bg:rgba(255,255,255,.08)",
            "--grid-c:rgba(255,255,255,.075)",
            "--line-c:rgba(255,255,255,.09)",
            "--doodle-ink:rgba(250,250,250,.76)",
            "--doodle-sh:rgba(0,0,0,.38)",
            "--dash-c:rgba(255,255,255,.36)",
        ])
        if eff_bg:
            r, g, b = _hex_to_rgb(eff_bg)
            r2, g2, b2 = min(255, r + 14), min(255, g + 14), min(255, b + 16)
            decls.extend([
                f"--bg:{eff_bg}",
                f"--bg2:#{r2:02X}{g2:02X}{b2:02X}",
                f"--sub:rgba({r},{g},{b},.78)",
            ])

    if card_bg:
        decls.append(f"--card:{card_bg}")

    if ac1:
        r, g, b = _hex_to_rgb(ac1)
        btn_tx = "#09090b" if _luminance(r, g, b) >= 0.45 else "#ffffff"
        decls.extend([
            f"--ac:{ac1}",
            f"--accent:{ac1}",
            f"--g1:rgba({r},{g},{b},.48)",
            f"--wc1:rgba({r},{g},{b},.24)",
            f"--btn-tx:{btn_tx}",
        ])

    if ac2:
        r, g, b = _hex_to_rgb(ac2)
        decls.extend([
            f"--ac2:{ac2}",
            f"--g2:rgba({r},{g},{b},.44)",
            f"--wc2:rgba({r},{g},{b},.20)",
        ])

    if not decls:
        return ""
    return f"html[data-theme]{{{';'.join(decls)}}}"


def _image_has_real_alpha(path: Path) -> bool:
    """Phát hiện ảnh có pixel alpha trong suốt thực sự (khác PNG nền đặc)."""
    try:
        with Image.open(path) as im:
            has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
            if not has_alpha:
                return False
            alpha = im.convert("RGBA").getchannel("A")
            lo, _ = alpha.getextrema()
            return lo < 245
    except Exception:  # noqa: BLE001
        return False


def _load_product_assets(filenames: Any) -> list[dict[str, Any]]:
    """Đọc ảnh sản phẩm từ static/uploads/ và mã hóa data URI ngay tại bước render HTML."""
    if not isinstance(filenames, list):
        return []
    assets: list[dict[str, Any]] = []
    for raw in filenames[:3]:
        name = os.path.basename(str(raw or "").strip())
        if not name or name != str(raw or "").strip():
            continue
        ext = Path(name).suffix.lower()
        mime = _MIME_BY_EXT.get(ext)
        if not mime:
            continue
        path = UPLOADS_DIR / name
        if not path.is_file():
            continue
        try:
            b64 = base64.b64encode(path.read_bytes()).decode("ascii")
            assets.append({
                "src": f"data:{mime};base64,{b64}",
                "transparent": _image_has_real_alpha(path),
            })
        except OSError:
            continue
    return assets


def _safe_scene(raw: dict[str, Any], index: int, fallback_outro: str = "pulse_ring") -> dict[str, Any]:
    layout = str(raw.get("layout") or "")
    if layout not in LAYOUTS:
        layout = STANDARD_LAYOUTS[index % len(STANDARD_LAYOUTS)]
    items = raw.get("items")
    items = [_s(x, 90) for x in items] if isinstance(items, list) else []
    subtext = _s(raw.get("subtext"), 130)
    if layout == "before_after":
        items = [strip_before_after_prefix(x) for x in items]
        subtext = strip_before_after_prefix(subtext)
    outro_style = str(raw.get("outro_style") or "").strip().lower()
    if outro_style not in OUTRO_STYLES:
        outro_style = fallback_outro if fallback_outro in OUTRO_STYLES else OUTRO_STYLES[0]
    try:
        image_index = max(0, min(2, int(raw.get("image_index", 0))))
    except (TypeError, ValueError):
        image_index = 0
    return {
        "id": raw.get("id", index + 1),
        "layout": layout,
        "voice": _s(raw.get("voice"), 320),
        "headline": _s(raw.get("headline"), 90),
        "subtext": subtext,
        "badge": _s(raw.get("badge"), 28),
        "items": [x for x in items if x][:3],
        "metric_value": _s(raw.get("metric_value"), 16),
        "metric_label": _s(raw.get("metric_label"), 40),
        "outro_style": outro_style,
        "image_index": image_index,
    }


def _json_for_script(data: Any) -> str:
    text = json.dumps(data, ensure_ascii=False)
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def build_timeline_html(storyboard: dict[str, Any], durations_ms: list[int | float]) -> str:
    theme = storyboard.get("theme")
    if theme not in THEMES:
        theme = DEFAULT_THEME
    top_outro = str(storyboard.get("outro_style") or "").strip().lower()
    if top_outro not in OUTRO_STYLES:
        top_outro = OUTRO_STYLES[0]
    scenes = [
        _safe_scene(sc, i, fallback_outro=top_outro)
        for i, sc in enumerate(storyboard.get("scenes") or [])
        if isinstance(sc, dict)
    ]
    if not scenes:
        raise ValueError("Storyboard không có cảnh nào.")
    durs = [max(500, int(round(float(d)))) for d in durations_ms][: len(scenes)]
    if len(durs) != len(scenes):
        raise ValueError("Số thời lượng không khớp số cảnh.")

    show_counter = bool(storyboard.get("show_counter", True))
    show_subtitle = bool(storyboard.get("show_subtitle", True))
    custom_colors = sanitize_custom_colors(storyboard.get("custom_colors"))
    visual = _resolve_visual_config(theme, custom_colors)
    product_assets = _load_product_assets(storyboard.get("product_images"))

    payload = {
        "theme": theme,
        "mode": visual["mode"],
        "glow": visual["glow"],
        "backdrop": visual["backdrop"],
        "card_style": visual["card_style"],
        "scenes": scenes,
        "durations": durs,
        "show_counter": show_counter,
        "show_subtitle": show_subtitle,
        "product_assets": product_assets,
    }
    return (
        _HTML.replace("__THEME__", theme)
        .replace("__MODE__", visual["mode"])
        .replace("__GLOW__", visual["glow"])
        .replace("__BACKDROP__", visual["backdrop"])
        .replace("__CARD_STYLE__", visual["card_style"])
        .replace("__CUSTOM_CSS__", _build_custom_color_css(theme, custom_colors, visual))
        .replace("__DATA__", _json_for_script(payload))
    )


_HTML = r"""<!DOCTYPE html>
<html lang="vi" data-theme="__THEME__" data-mode="__MODE__" data-glow="__GLOW__" data-backdrop="__BACKDROP__" data-card-style="__CARD_STYLE__">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=720, initial-scale=1, user-scalable=no">
<title>timeline</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
html,body{width:720px;height:1280px;overflow:hidden;margin:0;padding:0;background:#000}
html[data-theme]{--card-sh:0 10px 28px rgba(0,0,0,.22);--sub-tx:var(--tx);--sub-bd:var(--cb);--sbar-bg:rgba(127,127,127,.13);--grid-c:rgba(255,255,255,.07);--line-c:rgba(255,255,255,.085);--doodle-ink:rgba(250,250,250,.76);--doodle-sh:rgba(0,0,0,.35);--dash-c:rgba(255,255,255,.35);--wc1:rgba(96,165,250,.22);--wc2:rgba(167,139,250,.18)}
html[data-theme=linear-dark]{--bg:#09090b;--bg2:#101014;--g1:rgba(59,130,246,.55);--g2:rgba(139,92,246,.5);--tx:#fafafa;--mu:#a1a1aa;--card:rgba(255,255,255,.06);--cb:rgba(255,255,255,.12);--ac:#60a5fa;--accent:#60a5fa;--ac2:#a78bfa;--good:#34d399;--bad:#f87171;--sub:rgba(9,9,11,.68);--btn-tx:#09090b;--term:#0b0b0f}
html[data-theme=cyber-neon]{--bg:#0a0414;--bg2:#12062a;--g1:rgba(217,70,239,.55);--g2:rgba(34,211,238,.5);--tx:#fdf4ff;--mu:#c4b5fd;--card:rgba(217,70,239,.08);--cb:rgba(34,211,238,.35);--ac:#22d3ee;--accent:#22d3ee;--ac2:#e879f9;--good:#4ade80;--bad:#fb7185;--sub:rgba(10,4,20,.72);--btn-tx:#0a0414;--term:#07030f;--wc1:rgba(217,70,239,.22);--wc2:rgba(34,211,238,.20)}
html[data-theme=apple-light]{--bg:#f5f5f7;--bg2:#ffffff;--g1:rgba(0,113,227,.22);--g2:rgba(175,82,222,.2);--tx:#18181b;--mu:#52525b;--card:rgba(255,255,255,.92);--cb:rgba(24,24,27,.12);--card-sh:0 8px 24px rgba(24,24,27,.08),0 1px 3px rgba(24,24,27,.06);--ac:#0071e3;--accent:#0071e3;--ac2:#af52de;--good:#059669;--bad:#dc2626;--sub:rgba(255,255,255,.92);--sub-tx:#18181b;--sub-bd:rgba(24,24,27,.14);--btn-tx:#ffffff;--term:#1d1d1f;--sbar-bg:rgba(24,24,27,.05);--grid-c:rgba(24,24,27,.075);--line-c:rgba(24,24,27,.09);--doodle-ink:rgba(24,24,27,.76);--doodle-sh:rgba(24,24,27,.14);--dash-c:rgba(24,24,27,.36);--wc1:rgba(244,114,182,.20);--wc2:rgba(251,191,36,.20)}
html[data-theme=sunset-glow]{--bg:#1a0510;--bg2:#2a0a18;--g1:rgba(251,113,60,.6);--g2:rgba(236,72,153,.55);--tx:#fff7ed;--mu:#fdba9b;--card:rgba(255,255,255,.08);--cb:rgba(251,146,60,.35);--ac:#fb923c;--accent:#fb923c;--ac2:#f472b6;--good:#86efac;--bad:#fda4af;--sub:rgba(26,5,16,.70);--btn-tx:#2a0a18;--term:#16040d;--wc1:rgba(251,146,60,.24);--wc2:rgba(244,114,182,.22)}
__CUSTOM_CSS__
body{font-family:'Segoe UI','Segoe UI Emoji',system-ui,sans-serif;color:var(--tx);position:relative;-webkit-font-smoothing:antialiased}
#stage{position:absolute;top:0;left:0;width:360px;height:640px;transform:scale(2);transform-origin:top left;overflow:hidden;background:linear-gradient(160deg,var(--bg2),var(--bg) 60%);word-break:break-word;overflow-wrap:anywhere}
#backdrop{position:absolute;inset:0;pointer-events:none;z-index:0}
#doodle-layer{position:absolute;inset:0;pointer-events:none;z-index:3}
.glow{position:absolute;border-radius:50%;filter:blur(60px);pointer-events:none;z-index:1}
.glow.a{width:260px;height:260px;left:-80px;top:-60px;background:var(--g1);animation:drift1 9s ease-in-out infinite alternate}
.glow.b{width:240px;height:240px;right:-90px;bottom:60px;background:var(--g2);animation:drift2 11s ease-in-out infinite alternate}
@keyframes drift1{to{transform:translate(70px,90px) scale(1.15)}}
@keyframes drift2{to{transform:translate(-60px,-80px) scale(1.2)}}
/* glow modes */
html[data-glow=none] .glow,html[data-glow=none] .orb{display:none!important}
html[data-glow=none] #prog{box-shadow:none}
html[data-glow=none] .pill.glow2{animation:none;box-shadow:none}
html[data-glow=none] .sbtn,html[data-glow=none] .bar,html[data-glow=none] .cta-card-btn,html[data-glow=none] .cta-ribbon{box-shadow:none}
html[data-glow=none] .ctabtn{animation:none;box-shadow:0 4px 14px rgba(0,0,0,.14)}
html[data-glow=none] .prod-card{box-shadow:var(--card-sh)}
html[data-glow=subtle] .glow{opacity:.15;filter:blur(70px)}
html[data-glow=subtle] .orb{opacity:.15;filter:blur(44px)}
html[data-glow=subtle] .pill.glow2{animation:none;box-shadow:0 0 6px var(--g1)}
/* backdrops (360x640 stage) */
html[data-backdrop=flat] #stage{background:linear-gradient(175deg,var(--bg2),var(--bg) 72%)}
html[data-backdrop=grid] #backdrop{background-image:linear-gradient(to right,var(--grid-c) 1px,transparent 1px),linear-gradient(to bottom,var(--grid-c) 1px,transparent 1px);background-size:24px 24px}
html[data-backdrop=lined] #backdrop{background-image:repeating-linear-gradient(to bottom,transparent 0,transparent 23px,var(--line-c) 23px,var(--line-c) 24px);background-position:0 12px}
html[data-backdrop=lined] #backdrop::after{content:'';position:absolute;top:0;bottom:0;left:26px;width:1px;background:rgba(244,63,94,.16)}
html[data-backdrop=watercolor] #backdrop{background-image:radial-gradient(ellipse 230px 185px at 14% 16%,var(--wc1),transparent 72%),radial-gradient(ellipse 240px 200px at 88% 26%,var(--wc2),transparent 72%),radial-gradient(ellipse 260px 210px at 20% 82%,var(--wc2),transparent 74%),radial-gradient(ellipse 210px 175px at 86% 86%,var(--wc1),transparent 72%)}
html[data-backdrop=watercolor] #backdrop::after{content:'';position:absolute;inset:0;background-image:repeating-radial-gradient(circle at 0 0,rgba(120,100,80,.028) 0,rgba(120,100,80,.028) 1px,transparent 1px,transparent 4px)}
html[data-backdrop=starlight] #backdrop{background-image:radial-gradient(circle at 50% 20%,rgba(253,230,138,.08),transparent 58%)}
html[data-backdrop=starlight] #backdrop::before,html[data-backdrop=starlight] #backdrop::after{content:'';position:absolute;inset:0;pointer-events:none}
html[data-backdrop=starlight] #backdrop::before{background-image:radial-gradient(1.2px 1.2px at 18px 34px,#fef3c7,transparent),radial-gradient(1px 1px at 94px 82px,#fde68a,transparent),radial-gradient(1.4px 1.4px at 176px 46px,#ffffff,transparent),radial-gradient(1px 1px at 268px 68px,#fde68a,transparent),radial-gradient(1.3px 1.3px at 322px 128px,#fef3c7,transparent),radial-gradient(1px 1px at 54px 192px,#ffffff,transparent),radial-gradient(1.4px 1.4px at 148px 236px,#fde68a,transparent),radial-gradient(1px 1px at 296px 264px,#fef3c7,transparent),radial-gradient(1.3px 1.3px at 42px 388px,#fde68a,transparent),radial-gradient(1px 1px at 212px 442px,#ffffff,transparent),radial-gradient(1.4px 1.4px at 318px 516px,#fde68a,transparent),radial-gradient(1.2px 1.2px at 86px 568px,#fef3c7,transparent);animation:starTwinkle 3.6s ease-in-out infinite alternate}
html[data-backdrop=starlight] #backdrop::after{background-image:radial-gradient(1px 1px at 62px 118px,#fde68a,transparent),radial-gradient(1.3px 1.3px at 228px 112px,#ffffff,transparent),radial-gradient(1px 1px at 336px 206px,#fde68a,transparent),radial-gradient(1.2px 1.2px at 28px 294px,#fef3c7,transparent),radial-gradient(1.4px 1.4px at 188px 334px,#fde68a,transparent),radial-gradient(1px 1px at 304px 392px,#ffffff,transparent),radial-gradient(1.2px 1.2px at 116px 484px,#fde68a,transparent),radial-gradient(1.3px 1.3px at 264px 576px,#fef3c7,transparent);animation:starTwinkle 4.8s ease-in-out 1.2s infinite alternate}
@keyframes starTwinkle{0%{opacity:.35}100%{opacity:.95}}
html[data-backdrop=tech_grid] #backdrop{background-image:linear-gradient(to right,var(--grid-c) 1px,transparent 1px),linear-gradient(to bottom,var(--grid-c) 1px,transparent 1px),radial-gradient(circle,var(--ac) 1px,transparent 1.3px);background-size:32px 32px,32px 32px,64px 64px;background-position:0 0,0 0,-1px -1px;mask-image:radial-gradient(ellipse 92% 86% at 50% 48%,#000 55%,transparent 100%);-webkit-mask-image:radial-gradient(ellipse 92% 86% at 50% 48%,#000 55%,transparent 100%)}
#prog{position:absolute;left:0;top:0;height:3px;width:100%;transform-origin:left;transform:scaleX(0);background:linear-gradient(90deg,var(--ac),var(--ac2));z-index:20;box-shadow:0 0 10px var(--ac)}
#badge{position:absolute;right:16px;top:22px;z-index:20;font-size:11px;font-weight:700;letter-spacing:.08em;color:var(--mu);font-variant-numeric:tabular-nums;padding:3px 9px;border-radius:99px;background:var(--card);border:1px solid var(--cb)}
#scene{position:absolute;left:20px;right:20px;top:58px;bottom:112px;z-index:5}
#scene.no-sub{bottom:30px}
.scene-root{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;transform:scale(var(--fit,1));transform-origin:center center;animation:sceneIn .55s cubic-bezier(.22,1,.36,1) both;transition:opacity .2s,transform .2s}
.scene-root.out{opacity:0;transform:translateY(-8px) scale(calc(var(--fit,1) * .98))}
@keyframes sceneIn{from{opacity:0;transform:translateY(18px) scale(calc(var(--fit,1) * .97))}to{opacity:1;transform:scale(var(--fit,1))}}
#subtitle{position:absolute;left:14px;right:14px;bottom:22px;z-index:20;min-height:48px;display:flex;align-items:center;justify-content:center;text-align:center;padding:9px 13px;border-radius:16px;background:var(--sub);color:var(--sub-tx);border:1px solid var(--sub-bd);box-shadow:var(--card-sh);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);font-size:12.5px;line-height:1.4;font-weight:500;overflow:hidden;max-height:84px}
#subtitle.sw{animation:fadeUp .4s ease both}
.col{width:100%;display:flex;flex-direction:column;align-items:center;gap:12px;text-align:center}
.pill{display:inline-block;max-width:100%;padding:5px 13px;border-radius:99px;font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--ac);background:var(--card);border:1px solid var(--ac)}
.pill.glow2{animation:pillGlow 1.8s ease-in-out infinite alternate}
@keyframes pillGlow{from{box-shadow:0 0 4px var(--ac)}to{box-shadow:0 0 18px var(--ac),0 0 4px var(--ac2)}}
.h1{font-size:31px;line-height:1.18;font-weight:800;letter-spacing:-.01em;text-align:center}
.h2{font-size:21px;line-height:1.22;font-weight:800;text-align:center;letter-spacing:-.005em}
.sub{font-size:14px;line-height:1.45;color:var(--mu);text-align:center;max-width:300px}
.grad{background:linear-gradient(90deg,var(--ac),var(--ac2));-webkit-background-clip:text;background-clip:text;color:transparent}
.glass{background:var(--card);border:1px solid var(--cb);border-radius:18px;box-shadow:var(--card-sh);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px)}
/* card styles */
html[data-card-style=clean] .glass{border-radius:18px;backdrop-filter:none;-webkit-backdrop-filter:none;box-shadow:var(--card-sh)}
html[data-card-style=glass] .glass{border-radius:18px;backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);box-shadow:var(--card-sh),inset 0 1px 0 rgba(255,255,255,.16)}
html[data-card-style=doodle] .glass{border:1.8px solid var(--doodle-ink);border-radius:16px 20px 15px 19px / 19px 15px 20px 16px;box-shadow:3px 3px 0 var(--doodle-sh);backdrop-filter:none;-webkit-backdrop-filter:none;position:relative}
html[data-card-style=doodle] .cta-card{overflow:visible}
html[data-card-style=doodle] .cta-line{display:none}
html[data-card-style=doodle] .swin::before,html[data-card-style=doodle] .cta-card::before,html[data-card-style=doodle] .card:first-child::before,html[data-card-style=doodle] .ba.good::before{content:'';position:absolute;top:-7px;left:50%;transform:translateX(-50%) rotate(-2.5deg);width:54px;height:13px;border-radius:2px;background:var(--ac);opacity:.38;pointer-events:none;z-index:2}
html[data-card-style=doodle] #subtitle{border:1.8px solid var(--doodle-ink);border-radius:14px 18px 13px 17px / 17px 13px 18px 14px;box-shadow:2.5px 2.5px 0 var(--doodle-sh);backdrop-filter:none;-webkit-backdrop-filter:none}
html[data-card-style=doodle] .pill,html[data-card-style=doodle] .chip,html[data-card-style=doodle] #badge{border:1.5px solid var(--doodle-ink);box-shadow:2px 2px 0 var(--doodle-sh)}
html[data-card-style=pop] .glass{border:2.5px solid #18181b!important;border-radius:14px;box-shadow:4px 4px 0 #18181b!important;backdrop-filter:none;-webkit-backdrop-filter:none}
html[data-card-style=pop] #subtitle{border:2.5px solid #18181b;border-radius:12px;box-shadow:4px 4px 0 #18181b;backdrop-filter:none;-webkit-backdrop-filter:none}
html[data-card-style=pop] .pill,html[data-card-style=pop] .chip{border:2px solid #18181b;box-shadow:2.5px 2.5px 0 #18181b}
html[data-card-style=pop] .sbtn,html[data-card-style=pop] .ctabtn,html[data-card-style=pop] .cta-card-btn,html[data-card-style=pop] .cta-ribbon{border:2.5px solid #18181b;box-shadow:4px 4px 0 #18181b;animation:none}
html[data-card-style=pop] #badge{border:2px solid #18181b;box-shadow:2px 2px 0 #18181b;color:var(--tx)}
html[data-card-style=dashed] .glass{border:1.5px dashed var(--dash-c)!important;border-radius:14px;box-shadow:none;backdrop-filter:none;-webkit-backdrop-filter:none}
html[data-card-style=dashed] #subtitle{border:1.5px dashed var(--dash-c);border-radius:12px;box-shadow:none;backdrop-filter:none;-webkit-backdrop-filter:none}
html[data-card-style=dashed] .pill,html[data-card-style=dashed] .chip,html[data-card-style=dashed] #badge{border:1.5px dashed var(--dash-c)}
html[data-mode=light] .phone{border-color:#27272a;box-shadow:0 12px 32px rgba(24,24,27,.16),0 0 0 1px var(--cb)}
html[data-mode=light] .term{box-shadow:0 10px 26px rgba(24,24,27,.16)}
html[data-mode=light] .prod-card{box-shadow:0 14px 32px rgba(24,24,27,.14)}
html[data-mode=light] .cta-card{box-shadow:0 14px 34px rgba(24,24,27,.10)}
.pop{animation:pop .6s cubic-bezier(.34,1.56,.64,1) both}
@keyframes pop{from{opacity:0;transform:scale(.6) translateY(14px)}to{opacity:1;transform:none}}
.fade-up{animation:fadeUp .6s cubic-bezier(.22,1,.36,1) both}
@keyframes fadeUp{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
.slide-l{animation:slideL .7s cubic-bezier(.34,1.3,.64,1) both}
.slide-r{animation:slideR .7s cubic-bezier(.34,1.3,.64,1) both}
@keyframes slideL{from{opacity:0;transform:translateX(-120px)}to{opacity:1;transform:none}}
@keyframes slideR{from{opacity:0;transform:translateX(120px)}to{opacity:1;transform:none}}
.word{display:inline-block;animation:wordIn .6s cubic-bezier(.34,1.56,.64,1) both}
@keyframes wordIn{from{opacity:0;transform:translateY(26px) scale(.7);filter:blur(6px)}to{opacity:1;transform:none;filter:none}}
/* hero */
.hero{position:relative;width:100%;display:flex;flex-direction:column;align-items:center;gap:16px;text-align:center}
.orb{position:absolute;border-radius:50%;filter:blur(34px);z-index:-1;opacity:.75}
.orb.o1{width:170px;height:170px;background:var(--g1);left:-20px;top:-70px;animation:orb1 4s ease-in-out infinite alternate}
.orb.o2{width:150px;height:150px;background:var(--g2);right:-10px;bottom:-60px;animation:orb2 5s ease-in-out infinite alternate}
@keyframes orb1{to{transform:translate(110px,60px) scale(1.3)}}
@keyframes orb2{to{transform:translate(-110px,-50px) scale(1.25)}}
/* search */
.swin{width:100%;padding:14px;display:flex;flex-direction:column;gap:12px}
.sdots{display:flex;gap:6px}.sdots i{width:9px;height:9px;border-radius:50%;display:block}
.sbar{display:flex;align-items:center;gap:9px;padding:11px 13px;border-radius:12px;background:var(--sbar-bg);border:1px solid var(--cb);min-height:46px;font-size:15px;font-weight:600}
.sbar svg{flex:none;width:17px;height:17px;stroke:var(--mu)}
.typed{min-width:0;flex:1;word-break:break-word}
.caret{display:inline-block;width:2px;height:18px;background:var(--ac);margin-left:1px;vertical-align:middle;animation:blink .8s steps(1) infinite}
@keyframes blink{50%{opacity:0}}
.sbtn{align-self:flex-end;padding:9px 22px;border-radius:11px;font-weight:700;font-size:14px;color:var(--btn-tx);background:linear-gradient(90deg,var(--ac),var(--ac2));box-shadow:0 0 16px var(--ac);transition:transform .12s}
.sbtn.press{animation:clickPulse .55s ease both}
@keyframes clickPulse{0%{transform:scale(1)}35%{transform:scale(.88);box-shadow:0 0 34px var(--ac2)}100%{transform:scale(1);box-shadow:0 0 16px var(--ac)}}
.results{width:100%;display:flex;flex-direction:column;gap:8px;min-height:10px}
.res{padding:10px 13px;border-radius:12px;font-size:13px;line-height:1.35;opacity:0}
.results.show .res{animation:fadeUp .5s cubic-bezier(.22,1,.36,1) both}
.res b{color:var(--ac);margin-right:6px}
/* social */
.cards{width:100%;display:flex;flex-direction:column;gap:8px}
.card{padding:9px 11px;display:flex;flex-direction:column;gap:6px}
.chead{display:flex;align-items:center;gap:9px}
.av{width:30px;height:30px;border-radius:50%;background:linear-gradient(135deg,var(--ac),var(--ac2));display:flex;align-items:center;justify-content:center;font-weight:800;font-size:13px;color:var(--btn-tx);flex:none}
.cname{font-size:12.5px;font-weight:700;flex:1;min-width:0}.cplat{font-size:10.5px;color:var(--mu);font-weight:600}
.ctext{font-size:13px;line-height:1.38}
.cfoot{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--mu);font-variant-numeric:tabular-nums}
.heart{color:#fb7185;font-weight:700}
.tag{margin-left:auto;padding:2px 9px;border-radius:99px;font-size:10.5px;font-weight:800;animation:tagBlink 1.1s ease-in-out infinite}
.tag.hot{color:#fb923c;border:1px solid #fb923c;background:rgba(251,146,60,.14)}
.tag.pain{color:var(--bad);border:1px solid var(--bad);background:rgba(248,113,113,.14)}
@keyframes tagBlink{50%{opacity:.45;transform:scale(.96)}}
/* stats */
.big{font-size:68px;line-height:1;font-weight:900;letter-spacing:-.03em;font-variant-numeric:tabular-nums;white-space:nowrap}
.mlabel{font-size:14px;color:var(--mu);font-weight:600;text-align:center}
.chart{display:flex;align-items:flex-end;justify-content:center;gap:12px;height:100px;width:100%;padding:0 18px}
.bar{flex:1;max-width:48px;border-radius:9px 9px 3px 3px;background:linear-gradient(180deg,var(--ac),var(--ac2));transform-origin:bottom;animation:grow .9s cubic-bezier(.34,1.2,.64,1) both;box-shadow:0 0 14px var(--g2)}
@keyframes grow{from{transform:scaleY(0);opacity:.2}to{transform:none;opacity:1}}
.chips{display:flex;flex-wrap:wrap;justify-content:center;gap:7px}
.chip{padding:5px 11px;border-radius:99px;font-size:12px;font-weight:600;background:var(--card);border:1px solid var(--cb)}
/* before/after */
.ba{width:100%;padding:15px 16px;display:flex;flex-direction:column;gap:7px}
.ba.bad{border:1.5px solid rgba(248,113,113,.45);background:rgba(248,113,113,.07)}
.ba.good{border:1.5px solid rgba(52,211,153,.7);background:rgba(52,211,153,.09);box-shadow:0 0 22px rgba(52,211,153,.2)}
.balabel{font-size:12px;font-weight:800;letter-spacing:.08em;text-transform:uppercase}
.ba.bad .balabel{color:var(--bad)}.ba.good .balabel{color:var(--good)}
.batext{font-size:15px;line-height:1.38;font-weight:600}
.vs{font-size:11px;font-weight:800;color:var(--mu);letter-spacing:.2em}
/* phone */
.phone{width:200px;height:336px;border-radius:32px;border:6px solid #27272a;background:linear-gradient(180deg,var(--bg2),var(--bg));position:relative;overflow:hidden;box-shadow:0 14px 40px rgba(0,0,0,.35),0 0 0 1px var(--cb)}
html[data-theme=apple-light] .phone{border-color:#1d1d1f}
.notch{position:absolute;left:50%;top:6px;width:64px;height:16px;border-radius:99px;background:#000;transform:translateX(-50%);z-index:3}
.pscreen{position:absolute;inset:0;padding:34px 10px 10px;display:flex;flex-direction:column;gap:9px}
.ptime{text-align:center;font-size:30px;font-weight:300;margin-bottom:2px}
.bubble{display:flex;gap:8px;align-items:flex-start;padding:9px 10px;border-radius:15px;background:var(--card);border:1px solid var(--cb);font-size:11.5px;line-height:1.35;animation:bubbleIn .55s cubic-bezier(.34,1.56,.64,1) both}
@keyframes bubbleIn{from{opacity:0;transform:translateY(34px) scale(.8)}to{opacity:1;transform:none}}
.bic{width:22px;height:22px;border-radius:7px;background:linear-gradient(135deg,var(--ac),var(--ac2));flex:none;display:flex;align-items:center;justify-content:center;font-size:12px}
/* terminal */
.term{width:100%;border-radius:14px;overflow:hidden;background:var(--term);border:1px solid var(--cb);box-shadow:0 12px 34px rgba(0,0,0,.35)}
.tbar{display:flex;gap:6px;padding:10px 12px;background:rgba(127,127,127,.18)}
.tbar i{width:11px;height:11px;border-radius:50%;display:block}
.tbody{padding:13px 13px 15px;min-height:200px;font-family:'Cascadia Mono',Consolas,'Courier New',monospace;font-size:12px;line-height:1.55;color:#e4e4e7}
.tl{white-space:pre-wrap;word-break:break-word;min-height:1.55em}
.tl.cmd{color:#22d3ee}.tl.ok{color:#4ade80}
.okb{padding:7px 18px;border-radius:99px;font-weight:800;font-size:13px;color:#052e16;background:#4ade80;box-shadow:0 0 22px rgba(74,222,128,.7)}
/* product_showcase */
.prod-stage{width:100%;display:flex;align-items:center;justify-content:center;padding:4px 0;position:relative}
.prod-float-wrap{display:flex;align-items:center;justify-content:center;perspective:700px}
.prod-float{display:block;max-width:236px;max-height:236px;width:auto;height:auto;object-fit:contain;filter:drop-shadow(0 20px 35px var(--accent));animation:prodFloat3D 4.2s ease-in-out infinite alternate;transform-style:preserve-3d}
@keyframes prodFloat3D{0%{transform:translateY(5px) rotateY(-9deg) rotateX(4deg) scale(1)}50%{transform:translateY(-8px) rotateY(4deg) rotateX(-2deg) scale(1.03)}100%{transform:translateY(-3px) rotateY(9deg) rotateX(3deg) scale(1.01)}}
.prod-card{position:relative;padding:10px;border-radius:22px;overflow:hidden;box-shadow:0 20px 44px rgba(0,0,0,.42),0 0 24px var(--g1);max-width:254px}
.prod-img{display:block;max-width:232px;max-height:224px;width:auto;height:auto;border-radius:14px;object-fit:contain}
.prod-shine{position:absolute;inset:-40% auto -40% -70%;width:52%;background:linear-gradient(105deg,rgba(255,255,255,0) 0%,rgba(255,255,255,.38) 50%,rgba(255,255,255,0) 100%);transform:skewX(-20deg);pointer-events:none;animation:shineSweep 2.4s cubic-bezier(.4,0,.2,1) infinite}
@keyframes shineSweep{0%{left:-75%;opacity:0}18%{opacity:1}65%{left:135%;opacity:1}100%{left:135%;opacity:0}}
/* cta */
.cta{position:relative;width:100%;display:flex;flex-direction:column;align-items:center;gap:16px;text-align:center;padding:30px 0}
.ring{position:absolute;left:50%;top:50%;width:230px;height:230px;margin:-115px 0 0 -115px;border-radius:50%;border:2px solid var(--ac);opacity:0;z-index:-1;animation:breathe 3.2s ease-in-out infinite}
.ring.r2{animation-delay:1.05s;border-color:var(--ac2)}.ring.r3{animation-delay:2.1s}
@keyframes breathe{0%{transform:scale(.55);opacity:.7}100%{transform:scale(1.55);opacity:0}}
.ctabtn{padding:13px 30px;border-radius:99px;font-weight:800;font-size:16px;color:var(--btn-tx);background:linear-gradient(90deg,var(--ac),var(--ac2));animation:btnBreath 1.6s ease-in-out infinite alternate}
@keyframes btnBreath{from{box-shadow:0 0 8px var(--ac);transform:scale(1)}to{box-shadow:0 0 30px var(--ac2);transform:scale(1.05)}}
.brand{font-size:12px;letter-spacing:.2em;color:var(--mu);font-weight:700;text-transform:uppercase}
/* cta minimal_card */
.cta-card{width:100%;padding:24px 20px 22px;display:flex;flex-direction:column;align-items:center;gap:14px;text-align:center;position:relative;overflow:hidden;box-shadow:0 22px 48px rgba(0,0,0,.38)}
.cta-line{position:absolute;left:0;right:0;top:0;height:3px;background:linear-gradient(90deg,var(--ac),var(--ac2))}
.cta-div{width:46px;height:2px;border-radius:99px;background:linear-gradient(90deg,var(--ac),var(--ac2));opacity:.75}
.cta-card-btn{width:100%;padding:13px 18px;border-radius:14px;font-weight:800;font-size:15px;color:var(--btn-tx);background:linear-gradient(90deg,var(--ac),var(--ac2));display:flex;align-items:center;justify-content:center;gap:8px;box-shadow:0 8px 24px var(--g1)}
/* cta kinetic_banner */
.cta-kinetic{position:relative;width:100%;display:flex;flex-direction:column;align-items:center;gap:16px;text-align:center;padding:18px 0}
.cta-stripe{width:100%;height:4px;border-radius:99px;background:linear-gradient(90deg,transparent,var(--ac),var(--ac2),transparent);animation:stripePulse 1.8s ease-in-out infinite alternate}
@keyframes stripePulse{from{opacity:.45;transform:scaleX(.84)}to{opacity:1;transform:scaleX(1)}}
.cta-ribbon{position:relative;overflow:hidden;padding:14px 32px;border-radius:14px;font-weight:900;font-size:16px;letter-spacing:.03em;text-transform:uppercase;color:var(--btn-tx);background:linear-gradient(95deg,var(--ac),var(--ac2));transform:skewX(-6deg);box-shadow:0 12px 30px var(--g1)}
.cta-ribbon span{display:inline-block;transform:skewX(6deg)}
</style>
</head>
<body>
<div id="stage">
  <div id="backdrop"></div>
  <div class="glow a"></div><div class="glow b"></div>
  <div id="doodle-layer"></div>
  <div id="prog"></div>
  <div id="badge">01 / 01</div>
  <div id="scene"></div>
  <div id="subtitle"></div>
</div>
<script>
(function(){
"use strict";
var DATA = __DATA__;
var SC = DATA.scenes, DUR = DATA.durations, N = SC.length;
var ASSETS = Array.isArray(DATA.product_assets) ? DATA.product_assets : [];
var SHOW_COUNTER = DATA.show_counter !== false;
var SHOW_SUB = DATA.show_subtitle !== false;
function $(id){return document.getElementById(id);}
function el(tag, cls, text, parent){var e=document.createElement(tag); if(cls) e.className=cls; if(text!=null) e.textContent=text; if(parent) parent.appendChild(e); return e;}
function dl(e, ms){e.style.animationDelay = ms+'ms'; return e;}
function clamp(x,a,b){return Math.min(b,Math.max(a,x));}
function easeOut(x){return 1-Math.pow(1-x,3);}
function pad(n){return (n<10?'0':'')+n;}
function group(n){return String(n).replace(/\B(?=(\d{3})+(?!\d))/g,'.');}
function svgSearch(parent){
  var s=document.createElementNS('http://www.w3.org/2000/svg','svg');
  s.setAttribute('viewBox','0 0 24 24'); s.setAttribute('fill','none'); s.setAttribute('stroke-width','2.4'); s.setAttribute('stroke-linecap','round');
  var c=document.createElementNS('http://www.w3.org/2000/svg','circle'); c.setAttribute('cx','11'); c.setAttribute('cy','11'); c.setAttribute('r','7'); s.appendChild(c);
  var p=document.createElementNS('http://www.w3.org/2000/svg','path'); p.setAttribute('d','m20 20-3.5-3.5'); s.appendChild(p);
  parent.appendChild(s); return s;
}
function items(s, fallback){ return (s.items && s.items.length) ? s.items : (fallback ? [fallback] : []); }
function parseMetric(str){
  var m=/^(\D*?)(\d[\d.,]*)(.*)$/.exec(str||'');
  if(!m) return null;
  var raw=m[2].replace(/[.,]+$/,''), grouped=/^\d{1,3}([.,]\d{3})+$/.test(raw), dec=0, decSep='.', val;
  if(grouped){ val=parseFloat(raw.replace(/[.,]/g,'')); }
  else {
    decSep = raw.indexOf(',')>=0 ? ',' : '.';
    var n = decSep===',' ? raw.replace(/\./g,'').replace(',','.') : raw;
    var i=n.indexOf('.');
    dec = i>=0 ? n.length-i-1 : 0;
    val=parseFloat(n);
  }
  if(isNaN(val)) return null;
  return {pre:m[1], suf:m[3], val:val, dec:dec, decSep:decSep, grouped:grouped};
}

var GRAD_UNITS = /^(?:tỷ|triệu|nghìn|ngàn|đ|đồng|lần|giây|phút|giờ|ngày|tháng|năm|%)$/i;
function pickGradSet(words){
  var set = new Set();
  if(!words || !words.length) return set;
  var hasNum = false;
  for(var i=0;i<words.length;i++){
    if(/\d/.test(words[i])){
      hasNum = true;
      set.add(i);
      if(i+1 < words.length){
        var nxt = words[i+1].replace(/^[(\["'«]+|[.,!?;:)\]"'»]+$/g,'').toLowerCase();
        if(GRAD_UNITS.test(nxt)) set.add(i+1);
      }
    }
  }
  if(hasNum) return set;
  if(words.length >= 4){ set.add(words.length-2); set.add(words.length-1); }
  else if(words.length >= 2){ set.add(words.length-1); }
  return set;
}

var B = {};

B.hero_hook = function(s, root){
  var w=el('div','hero',null,root);
  el('div','orb o1',null,w); el('div','orb o2',null,w);
  if(s.badge){ dl(el('div','pill glow2 pop',s.badge,w),100); }
  var h=el('h1','h1',null,w);
  var words=(s.headline||'').split(/\s+/).filter(Boolean);
  var gradSet=pickGradSet(words);
  words.forEach(function(t,i){ var sp=el('span','word'+(gradSet.has(i)?' grad':''),t,h); dl(sp,350+i*90); h.appendChild(document.createTextNode(' ')); });
  if(s.subtext) dl(el('p','sub fade-up',s.subtext,w), 350+words.length*90+150);
};

B.search_typing = function(s, root){
  var w=el('div','col',null,root);
  if(s.badge) dl(el('div','pill pop',s.badge,w),50);
  if(s.subtext) dl(el('p','sub fade-up',s.subtext,w),120);
  var win=dl(el('div','glass swin pop',null,w),200);
  var dots=el('div','sdots',null,win);
  ['#f87171','#fbbf24','#34d399'].forEach(function(c){var d=el('i',null,null,dots); d.style.background=c;});
  var bar=el('div','sbar',null,win); svgSearch(bar);
  var typed=el('span','typed',null,bar); var caret=el('span','caret',null,bar);
  var btn=el('div','sbtn','Tìm ngay',win);
  var res=el('div','results',null,w);
  items(s).forEach(function(t,i){ var r=el('div','res glass',null,res); el('b',null,'›',r); r.appendChild(document.createTextNode(t)); dl(r,i*260); });
  var q=Array.from(s.headline||''), pressed=false;
  return function(t,dur){
    var st=600, td=clamp(dur*0.38,900,2300);
    var n=Math.floor(clamp((t-st)/td,0,1)*q.length);
    typed.textContent=q.slice(0,n).join('');
    if(!pressed && t>st+td+350){ pressed=true; btn.classList.add('press'); res.classList.add('show'); }
  };
};

B.social_cards = function(s, root){
  var w=el('div','col',null,root);
  if(s.badge) dl(el('div','pill pop',s.badge,w),50);
  el('h2','h2',s.headline,w);
  var list=el('div','cards',null,w);
  var its=items(s,s.subtext||s.headline).slice(0,3);
  var names=['@trend.daily','@nguoi.dung.that','@viral.hunter'], plats=['Threads','TikTok','Threads'];
  var m=parseMetric(s.metric_value);
  var targets=[m&&m.val>=10?Math.round(m.val):12400,3800,860];
  var hearts=[];
  its.forEach(function(t,i){
    var c=dl(el('div','glass card pop',null,list),300+i*450);
    var hd=el('div','chead',null,c);
    el('div','av',names[i].charAt(1).toUpperCase(),hd);
    el('div','cname',names[i],hd); el('div','cplat',plats[i],hd);
    el('div','ctext',t,c);
    var f=el('div','cfoot',null,c);
    el('span','heart','♥',f); var num=el('span',null,'0',f); hearts.push(num);
    if(i===0) el('span','tag hot','Viral',f);
    else if(i===1) el('span','tag pain','Nỗi đau',f);
  });
  return function(t){
    hearts.forEach(function(n,i){
      var local=t-(300+i*450+350);
      n.textContent=group(Math.round(targets[i]*easeOut(clamp(local/1400,0,1))));
    });
  };
};

B.stats_counter = function(s, root){
  var w=el('div','col',null,root);
  if(s.badge) dl(el('div','pill pop',s.badge,w),50);
  el('h2','h2',s.headline,w);
  var big=dl(el('div','big grad pop',null,w),150);
  var rawMetric=String(s.metric_value||'');
  if(rawMetric.length>=13) big.style.fontSize='32px';
  else if(rawMetric.length>=10) big.style.fontSize='38px';
  else if(rawMetric.length>=7) big.style.fontSize='50px';
  var m=parseMetric(rawMetric);
  if(!m) big.textContent=rawMetric;
  if(s.metric_label) dl(el('div','mlabel fade-up',s.metric_label,w),300);
  var ch=el('div','chart',null,w);
  [38,56,78,100].forEach(function(h,i){ var b=el('div','bar',null,ch); b.style.height=h+'%'; dl(b,500+i*180); });
  var its=items(s);
  if(its.length){ var cp=el('div','chips',null,w); its.forEach(function(t,i){ dl(el('span','chip fade-up',t,cp),1000+i*200); }); }
  return function(t){
    if(!m) return;
    var p=easeOut(clamp((t-250)/1800,0,1));
    var v=m.val*p, txt;
    txt = m.dec>0 ? v.toFixed(m.dec).replace('.', m.decSep) : (m.grouped ? group(Math.round(v)) : String(Math.round(v)));
    big.textContent=m.pre+txt+m.suf;
  };
};

B.before_after = function(s, root){
  function cleanBa(t){ return String(t||'').replace(/^(?:[\s\-–—•❌✅]*(?:trước|sau|before|after)\s*[:\-–—]+[\s\-–—]*)+/i,'').trim(); }
  var w=el('div','col',null,root);
  el('h2','h2',s.headline,w);
  var its=items(s,s.subtext);
  var a=dl(el('div','glass ba bad slide-l',null,w),250);
  el('div','balabel','❌ Trước',a); el('div','batext',cleanBa(its[0]||''),a);
  el('div','vs','VS',w);
  var b=dl(el('div','glass ba good slide-r',null,w),650);
  el('div','balabel','✅ Sau',b); el('div','batext',cleanBa(its[1]||s.subtext||''),b);
};

B.phone_mockup = function(s, root){
  var w=el('div','col',null,root);
  el('h2','h2',s.headline,w).style.fontSize='19px';
  var ph=dl(el('div','phone pop',null,w),150);
  el('div','notch',null,ph);
  var sc=el('div','pscreen',null,ph);
  el('div','ptime',s.badge||'9:41',sc);
  items(s,s.subtext).slice(0,3).forEach(function(t,i){
    var b=dl(el('div','bubble',null,sc),700+i*750);
    el('div','bic',['💬','🔔','✨'][i%3],b); el('div',null,t,b);
  });
};

B.terminal_code = function(s, root){
  var w=el('div','col',null,root);
  el('h2','h2',s.headline,w).style.fontSize='19px';
  var t=dl(el('div','term pop',null,w),100);
  var bar=el('div','tbar',null,t);
  ['#ff5f57','#febc2e','#28c840'].forEach(function(c){var d=el('i',null,null,bar); d.style.background=c;});
  var body=el('div','tbody',null,t);
  var slug=(s.headline||'build').toLowerCase().replace(/[^a-z0-9à-ỹ]+/gi,'-').replace(/^-+|-+$/g,'').slice(0,26)||'build';
  var lines=[{c:'cmd',t:'$ studio run '+slug}];
  items(s,s.subtext).forEach(function(x){ lines.push({c:'ok',t:'✔ '+x}); });
  var els=lines.map(function(l){ return el('div','tl '+l.c,'',body); });
  var okb=el('div','okb',s.badge||'Thành công',w); okb.style.opacity='0';
  var shown=false;
  return function(tm,dur){
    var gap=clamp((dur-1700)/lines.length,450,900), speed=26, endAt=0;
    lines.forEach(function(l,i){
      var st=500+i*gap, n=Math.floor(clamp((tm-st)/speed,0,l.t.length));
      els[i].textContent = tm>=st ? l.t.slice(0,n) : '';
      endAt=Math.max(endAt, st+l.t.length*speed);
    });
    if(!shown && tm>endAt+250){ shown=true; okb.style.opacity='1'; okb.style.animation='pop .6s cubic-bezier(.34,1.56,.64,1) both'; }
  };
};

B.product_showcase = function(s, root){
  if(!ASSETS.length){ return B.hero_hook(s, root); }
  var idx = clamp(parseInt(s.image_index, 10) || 0, 0, ASSETS.length - 1);
  var asset = ASSETS[idx] || ASSETS[0];
  var w = el('div','col',null,root);
  if(s.badge) dl(el('div','pill glow2 pop',s.badge,w),60);
  if(s.headline) dl(el('h2','h2 fade-up',s.headline,w),140);
  var stage = el('div','prod-stage',null,w);
  if(asset.transparent){
    var fw = dl(el('div','prod-float-wrap pop',null,stage),220);
    var im = el('img','prod-float',null,fw);
    im.src = asset.src;
    im.alt = '';
  } else {
    var card = dl(el('div','glass prod-card pop',null,stage),220);
    var im2 = el('img','prod-img',null,card);
    im2.src = asset.src;
    im2.alt = '';
    el('div','prod-shine',null,card);
  }
  if(s.subtext) dl(el('p','sub fade-up',s.subtext,w),420);
  var its = items(s).filter(function(t){ return t && t !== s.headline && t !== s.subtext; }).slice(0,2);
  if(its.length){
    var cp = el('div','chips',null,w);
    its.forEach(function(t,i){ dl(el('span','chip fade-up',t,cp),580+i*180); });
  }
};

B.cta_outro = function(s, root){
  var style = s.outro_style || 'pulse_ring';
  var ctaLabel=(s.items&&s.items[0]&&s.items[0].length<=24)?s.items[0]:'Thử ngay';
  if(style === 'minimal_card'){
    var card=dl(el('div','glass cta-card pop',null,root),80);
    el('div','cta-line',null,card);
    dl(el('div','pill pop',s.badge||'AI MOTION',card),180);
    dl(el('h1','h1 fade-up',s.headline,card),300);
    dl(el('div','cta-div fade-up',null,card),440);
    if(s.subtext) dl(el('p','sub fade-up',s.subtext,card),520);
    dl(el('div','cta-card-btn pop',ctaLabel+' →',card),720);
    return;
  }
  if(style === 'kinetic_banner'){
    var kw=el('div','cta-kinetic',null,root);
    dl(el('div','cta-stripe fade-up',null,kw),60);
    if(s.badge) dl(el('div','brand fade-up',s.badge,kw),120);
    var kh=el('h1','h1',null,kw);
    var words=(s.headline||'').split(/\s+/).filter(Boolean);
    var gradSet=pickGradSet(words);
    words.forEach(function(t,i){ var sp=el('span','word'+(gradSet.has(i)?' grad':''),t,kh); dl(sp,220+i*85); kh.appendChild(document.createTextNode(' ')); });
    if(s.subtext) dl(el('p','sub fade-up',s.subtext,kw), 260+words.length*85+100);
    var rib=dl(el('div','cta-ribbon pop',null,kw), 360+words.length*85+160);
    el('span',null,ctaLabel,rib);
    el('div','prod-shine',null,rib);
    dl(el('div','cta-stripe fade-up',null,kw), 440+words.length*85+160);
    return;
  }
  var w=el('div','cta',null,root);
  el('div','ring',null,w); el('div','ring r2',null,w); el('div','ring r3',null,w);
  dl(el('div','brand fade-up',s.badge||'AI MOTION',w),50);
  dl(el('h1','h1 grad pop',s.headline,w),200);
  if(s.subtext) dl(el('p','sub fade-up',s.subtext,w),500);
  dl(el('div','ctabtn pop',ctaLabel,w),800);
};

var cur=-1, ups=null, rootEl=null, starts=[], total=0, running=false, t0=0;
(function(){var a=0; DUR.forEach(function(d){starts.push(a); a+=d;}); total=a;})();
if(!SHOW_COUNTER){ $('badge').style.display='none'; }
else { $('badge').textContent=pad(1)+' / '+pad(N); }
if(!SHOW_SUB){ $('subtitle').style.display='none'; $('scene').classList.add('no-sub'); }

(function initDecor(){
  var NS='http://www.w3.org/2000/svg';
  function mkSvg(w,h,vb,style){
    var s=document.createElementNS(NS,'svg');
    s.setAttribute('width',String(w)); s.setAttribute('height',String(h)); s.setAttribute('viewBox',vb);
    s.setAttribute('fill','none'); s.style.cssText='position:absolute;pointer-events:none;'+style;
    return s;
  }
  function mkEl(tag,attrs,p){
    var e=document.createElementNS(NS,tag);
    Object.keys(attrs).forEach(function(k){ e.setAttribute(k,String(attrs[k])); });
    p.appendChild(e); return e;
  }
  if(DATA.card_style==='doodle'){
    var dlHost=$('doodle-layer');
    var s1=mkSvg(30,30,'0 0 32 32','left:14px;top:18px;opacity:.68');
    mkEl('path',{d:'M16 2 C17 11 21 15 30 16 C21 17 17 21 16 30 C15 21 11 17 2 16 C11 15 15 11 16 2Z',stroke:'var(--ac)','stroke-width':'2','stroke-linejoin':'round',fill:'var(--ac)','fill-opacity':'.18'},s1);
    dlHost.appendChild(s1);
    var s2=mkSvg(28,28,'0 0 30 30','right:14px;top:92px;opacity:.6');
    mkEl('path',{d:'M15 3v6M15 21v6M3 15h6M21 15h6M6.5 6.5l4 4M19.5 19.5l4 4M23.5 6.5l-4 4M10.5 19.5l-4 4',stroke:'var(--ac2)','stroke-width':'2','stroke-linecap':'round'},s2);
    dlHost.appendChild(s2);
    var s3=mkSvg(64,18,'0 0 64 18','left:16px;bottom:112px;opacity:.55');
    mkEl('path',{d:'M3 12 Q16 4 31 11 T61 8',stroke:'var(--ac)','stroke-width':'2.4','stroke-linecap':'round'},s3);
    dlHost.appendChild(s3);
  }
  if(DATA.backdrop==='starlight'){
    var bp=$('backdrop');
    [[26,56,14,0],[314,96,12,0.9],[302,482,14,1.6],[32,448,11,0.4]].forEach(function(st){
      var sp=mkSvg(st[2],st[2],'0 0 24 24','left:'+st[0]+'px;top:'+st[1]+'px;animation:starTwinkle 3.2s ease-in-out '+st[3]+'s infinite alternate');
      mkEl('path',{d:'M12 1 L14.4 9.6 L23 12 L14.4 14.4 L12 23 L9.6 14.4 L1 12 L9.6 9.6 Z',fill:'#fde68a',opacity:'.85'},sp);
      bp.appendChild(sp);
    });
  }
})();

function fitScene(elRoot, elHost){
  if(!elRoot || !elHost) return;
  elRoot.style.setProperty('--fit','1');
  var avail = elHost.clientHeight;
  if(!avail) return;
  var childH = elRoot.firstElementChild ? elRoot.firstElementChild.scrollHeight : 0;
  var contentH = Math.max(elRoot.scrollHeight, childH);
  if(contentH > avail){
    var sc = clamp(avail / contentH, 0.80, 1);
    elRoot.style.setProperty('--fit', sc.toFixed(3));
  }
}

function showScene(i){
  var host=$('scene'); host.innerHTML='';
  var s=SC[i]; rootEl=el('div','scene-root',null,host);
  var fn=B[s.layout]||B.hero_hook;
  try{
    ups=fn(s,rootEl)||null;
  }catch(e){
    console.error(e);
    rootEl.innerHTML='';
    try{ ups=B.hero_hook(s,rootEl)||null; }catch(e2){ console.error(e2); ups=null; }
  }
  fitScene(rootEl, host);
  requestAnimationFrame(function(){ fitScene(rootEl, host); });
  if(SHOW_COUNTER){ $('badge').textContent=pad(i+1)+' / '+pad(N); }
  if(SHOW_SUB){
    var sub=$('subtitle'); sub.textContent=s.voice||''; sub.classList.remove('sw'); void sub.offsetWidth; sub.classList.add('sw');
  }
  cur=i;
}
function frame(){
  var e=performance.now()-t0, idx=N-1;
  if(e<total){ for(var i=0;i<N;i++){ if(e>=starts[i] && (i===N-1 || e<starts[i+1])){idx=i;break;} } }
  if(idx!==cur) showScene(idx);
  var t=Math.min(e,total)-starts[idx];
  if(typeof ups==='function') ups(t,DUR[idx]);
  if(idx<N-1) rootEl.classList.toggle('out', t>DUR[idx]-200);
  $('prog').style.transform='scaleX('+clamp(e/total,0,1)+')';
  if(e<total) requestAnimationFrame(frame); else window.__done=true;
}
window.__totalMs = total;
window.__done = false;
window.__startTimeline = function(){
  if(running) return; running=true;
  t0=performance.now(); frame();
};
window.__ready = true;
})();
</script>
</body>
</html>
"""
