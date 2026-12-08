"""Video Studio (AI Web-Motion Studio v2): tạo mới & chỉnh sửa video theo storyboard."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from core.video_maker import (
    MAX_INPUT_CHARS,
    fallback_storyboard,
    generate_storyboard_with_ai,
    normalize_theme,
    render_storyboard,
    resolve_persona,
    revise_storyboard_with_ai,
    sanitize_product_images,
)


def _result(storyboard: dict[str, Any], built: dict[str, Any], persona_key: str, model_used: str) -> dict[str, Any]:
    scenes = storyboard["scenes"]
    return {
        "filename": built["filename"],
        "duration": built["duration"],
        "voice_script": " ".join(s["voice"] for s in scenes),
        "slides": [s["headline"] for s in scenes],
        "model_used": model_used,
        "title": storyboard.get("title") or scenes[0]["headline"],
        "voice": persona_key,
        "storyboard": storyboard,
    }


async def create_video(
    content: str,
    use_ai: bool,
    voice_key: str,
    theme: str | None = None,
    product_images: list[str] | None = None,
) -> dict[str, Any]:
    content = (content or "").strip()
    if not content:
        raise ValueError("Vui lòng nhập nội dung để làm video.")
    content = content[:MAX_INPUT_CHARS]
    theme = normalize_theme(theme)
    persona_key, _ = resolve_persona(voice_key)
    valid_images = sanitize_product_images(product_images)

    storyboard: dict[str, Any] | None = None
    model_used = "Thủ công"
    if use_ai:
        try:
            storyboard, model_used = await asyncio.to_thread(
                generate_storyboard_with_ai, content, theme, valid_images
            )
        except Exception:  # noqa: BLE001
            storyboard = None
            model_used = "Thủ công (AI lỗi)"
    if storyboard is None:
        storyboard = await asyncio.to_thread(fallback_storyboard, content, theme, valid_images)

    built = await render_storyboard(storyboard, persona_key)
    return _result(storyboard, built, persona_key, model_used)


async def revise_video(
    old_storyboard: dict[str, Any], instruction: str, voice_key: str, theme: str | None = None
) -> dict[str, Any]:
    instruction = (instruction or "").strip()
    if not instruction:
        raise ValueError("Vui lòng nhập góp ý để sửa video.")
    if not isinstance(old_storyboard, dict) or not old_storyboard.get("scenes"):
        raise ValueError("Video này chưa có storyboard để chỉnh sửa.")
    old_theme = normalize_theme(str(old_storyboard.get("theme") or ""))
    req_theme = normalize_theme(theme)
    # Chỉ truyền hint khi người dùng thực sự đổi dropdown khác theme cũ; không ghi đè theme mới AI trả về.
    hint_theme = req_theme if (req_theme and req_theme != old_theme) else None
    persona_key, _ = resolve_persona(voice_key)
    try:
        storyboard, model_used = await asyncio.to_thread(
            revise_storyboard_with_ai, old_storyboard, instruction, hint_theme
        )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"AI không sửa được storyboard ({type(exc).__name__}). Hãy thử lại.") from exc
    # Luôn render lại toàn bộ các cảnh theo storyboard (theme/voice) mới, không dùng lại cache cũ.
    built = await render_storyboard(storyboard, persona_key)
    return _result(storyboard, built, persona_key, model_used)


def parse_storyboard(raw: str | None) -> dict[str, Any] | None:
    try:
        data = json.loads(raw or "")
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("scenes") else None
