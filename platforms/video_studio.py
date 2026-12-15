"""Video Studio (AI Web-Motion Studio v2): tạo mới & chỉnh sửa video theo storyboard."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from core.video_maker import (
    ALLOWED_BGM_EXTS,
    ALLOWED_VIDEO_EXTS,
    ASPECT_PRESETS,
    MAX_BGM_FILE_BYTES,
    MAX_CLIP_FILE_BYTES,
    MAX_INPUT_CHARS,
    MAX_MONTAGE_CLIPS,
    MAX_TOTAL_CLIPS_BYTES,
    MIN_MONTAGE_CLIPS,
    ORIGINAL_AUDIO_MODES,
    VALID_TRANSITIONS,
    _cleanup_dir,
    _register_active_work_dir,
    _unregister_active_work_dir,
    fallback_storyboard,
    generate_storyboard_with_ai,
    normalize_theme,
    process_auto_edit_montage_sync,
    render_storyboard,
    resolve_persona,
    revise_storyboard_with_ai,
    sanitize_product_images,
    synthesize_scene,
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
        "revision_history": storyboard.get("revision_history") or [],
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
        except Exception as exc:  # noqa: BLE001
            print(f"[Video Studio] AI storyboard lỗi, chuyển thủ công: {exc}", flush=True)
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


async def auto_edit_clip(
    clip_entries: list[tuple[Path, str]],
    work_dir: Path,
    bgm_path: Path | None = None,
    aspect_ratio: str = "16:9",
    clip_duration: float = 4.5,
    transition: str = "fade",
    original_audio_mode: str = "keep_first",
    opening_title: str = "",
    middle_caption: str = "",
    closing_title: str = "",
    voiceover_text: str = "",
    voice_gender: str = "female",
) -> dict[str, Any]:
    work_dir = Path(work_dir).resolve()
    _register_active_work_dir(work_dir)
    handed_off = False
    warnings: list[str] = []

    try:
        if len(clip_entries) < MIN_MONTAGE_CLIPS or len(clip_entries) > MAX_MONTAGE_CLIPS:
            raise ValueError(f"Vui lòng chọn từ {MIN_MONTAGE_CLIPS} đến {MAX_MONTAGE_CLIPS} clip nguồn để ghép video.")

        ar = (aspect_ratio or "16:9").strip()
        if ar not in ASPECT_PRESETS:
            raise ValueError('Tỷ lệ khung hình không hợp lệ (chỉ hỗ trợ "16:9" hoặc "9:16").')

        try:
            dur_val = float(clip_duration)
        except (TypeError, ValueError) as exc:
            raise ValueError("Thời lượng mỗi clip không hợp lệ.") from exc
        if dur_val < 2.0 or dur_val > 10.0:
            raise ValueError("Thời lượng mỗi clip phải nằm trong khoảng từ 2.0 đến 10.0 giây.")

        tr = (transition or "fade").strip().lower()
        if tr not in VALID_TRANSITIONS:
            raise ValueError('Hiệu ứng chuyển cảnh không hợp lệ (chọn "fade", "dissolve", "slideleft", "wipeleft" hoặc "random").')

        orig_mode = (original_audio_mode or "keep_first").strip().lower()
        if orig_mode not in ORIGINAL_AUDIO_MODES:
            raise ValueError('Chế độ tiếng gốc không hợp lệ (chọn "mute", "keep_first" hoặc "soft_all").')

        vo_clean = (voiceover_text or "").strip()[:2000]
        gender_key = "male" if (voice_gender or "").strip().lower() == "male" else "female"
        voiceover_mp3: Path | None = None
        tts_engine: str | None = None
        if vo_clean:
            _, persona = resolve_persona(gender_key)
            candidate_mp3 = work_dir / "voiceover_ai.mp3"
            print(f"[Auto-Edit] Đang tạo giọng lồng tiếng AI ({persona['voice']})...", flush=True)
            try:
                tts_engine = await synthesize_scene(vo_clean, persona, candidate_mp3)
                voiceover_mp3 = candidate_mp3
            except Exception as exc:  # noqa: BLE001
                print(f"[Auto-Edit] Lỗi tạo giọng lồng tiếng AI ({type(exc).__name__}): {exc}", flush=True)
                try:
                    candidate_mp3.unlink(missing_ok=True)
                except OSError:
                    pass
                voiceover_mp3 = None
                tts_engine = None
                warnings.append("Không tạo được giọng lồng tiếng AI nên video được ghép không kèm lời đọc.")

        handed_off = True
        return await asyncio.to_thread(
            process_auto_edit_montage_sync,
            clip_entries,
            work_dir,
            bgm_path,
            voiceover_mp3,
            ar,
            dur_val,
            tr,
            orig_mode,
            (opening_title or "").strip()[:140],
            (middle_caption or "").strip()[:180],
            (closing_title or "").strip()[:140],
            vo_clean,
            gender_key,
            tts_engine,
            warnings,
        )
    except Exception:
        if not handed_off:
            try:
                _cleanup_dir(work_dir)
            finally:
                _unregister_active_work_dir(work_dir)
        raise


__all__ = [
    "ALLOWED_BGM_EXTS",
    "ALLOWED_VIDEO_EXTS",
    "MAX_BGM_FILE_BYTES",
    "MAX_CLIP_FILE_BYTES",
    "MAX_MONTAGE_CLIPS",
    "MAX_TOTAL_CLIPS_BYTES",
    "MIN_MONTAGE_CLIPS",
    "auto_edit_clip",
    "create_video",
    "parse_storyboard",
    "revise_video",
]
