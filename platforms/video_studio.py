"""Video Studio: AI viết kịch bản (4 tầng) + dựng video 9:16."""

import asyncio
import json
import os
import re
from typing import Any

import requests
from dotenv import load_dotenv

from core.video_maker import clean_for_canvas, make_video

MAX_SLIDE_WORDS = 11
MAX_INPUT_CHARS = 3000

_SCRIPT_PROMPT = """B\u1ea1n l\u00e0 bi\u00ean k\u1ecbch video ng\u1eafn (TikTok/Reels) ti\u1ebfng Vi\u1ec7t. D\u1ef1a tr\u00ean n\u1ed9i dung/\u00fd t\u01b0\u1edfng d\u01b0\u1edbi \u0111\u00e2y, h\u00e3y vi\u1ebft k\u1ecbch b\u1ea3n video d\u1ecdc.

N\u1ed9i dung g\u1ed1c:
\"\"\"{content}\"\"\"

Tr\u1ea3 v\u1ec1 DUY NH\u1ea4T m\u1ed9t JSON thu\u1ea7n (kh\u00f4ng markdown, kh\u00f4ng gi\u1ea3i th\u00edch), to\u00e0n b\u1ed9 b\u1eb1ng ti\u1ebfng Vi\u1ec7t c\u00f3 d\u1ea5u, tuy\u1ec7t \u0111\u1ed1i kh\u00f4ng d\u00f9ng ti\u1ebfng Trung hay emoji:
{{
  "voice_script": "V\u0103n n\u00f3i ti\u1ebfng Vi\u1ec7t t\u1ef1 nhi\u00ean, m\u1edf \u0111\u1ea7u cu\u1ed1n h\u00fat, \u0111\u1ecdc trong 30-45 gi\u00e2y (kho\u1ea3ng 80-120 t\u1eeb), kh\u00f4ng hashtag, kh\u00f4ng link.",
  "slides": ["4 \u0111\u1ebfn 5 ti\u00eau \u0111\u1ec1 ng\u1eafn", "m\u1ed7i ti\u00eau \u0111\u1ec1 d\u01b0\u1edbi 12 t\u1eeb", "b\u00e1m s\u00e1t \u00fd ch\u00ednh t\u1eebng \u0111o\u1ea1n c\u1ee7a voice_script"]
}}"""


def _http_json(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: tuple[int, int]) -> dict[str, Any]:
    resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _parse_script_json(raw: str) -> dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip(), flags=re.IGNORECASE)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", cleaned)
        if not m:
            raise ValueError("Ph\u1ea3n h\u1ed3i AI kh\u00f4ng c\u00f3 JSON.")
        data = json.loads(m.group(0))
    if not isinstance(data, dict):
        raise ValueError("JSON kh\u00f4ng h\u1ee3p l\u1ec7.")
    return data


_CJK_RE = re.compile("[\u3400-\u9FFF\uF900-\uFAFF\u3040-\u30FF\uAC00-\uD7AF]")


def normalize_script(data: dict[str, Any]) -> dict[str, Any]:
    voice = str(data.get("voice_script") or "").strip()
    raw_slides = data.get("slides") or []
    if not voice or _CJK_RE.search(voice):
        raise ValueError("K\u1ecbch b\u1ea3n tr\u1ea3 v\u1ec1 r\u1ed7ng ho\u1eb7c l\u1eabn ch\u1eef H\u00e1n.")
    slides: list[str] = []
    for s in raw_slides if isinstance(raw_slides, list) else []:
        text = clean_for_canvas(str(s))
        if not text or _CJK_RE.search(text):
            continue
        slides.append(" ".join(text.split()[:MAX_SLIDE_WORDS]))
    if len(slides) < 4:
        raise ValueError("AI tr\u1ea3 v\u1ec1 \u00edt h\u01a1n 4 slide.")
    return {"voice_script": voice, "slides": slides[:5]}


def generate_script_with_ai(content: str) -> dict[str, Any]:
    """Chu\u1ed7i: gemini-4-hydrogen -> gemini-3.6-flash -> Groq llama-3.3-70b-versatile -> openrouter/free."""
    load_dotenv(override=True)
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    or_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    prompt = _SCRIPT_PROMPT.format(content=content[:MAX_INPUT_CHARS])
    errors: list[str] = []

    def bad(key: str) -> bool:
        return not key or "your_" in key.lower()

    if not bad(gemini_key):
        for model in ("gemini-4-hydrogen", "gemini-3.6-flash"):
            try:
                body = _http_json(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    {"Content-Type": "application/json", "x-goog-api-key": gemini_key},
                    {
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"temperature": 0.7, "responseMimeType": "application/json"},
                    },
                    (5, 25),
                )
                parts = (body["candidates"][0].get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                result = normalize_script(_parse_script_json(text))
                result["model_used"] = model
                return result
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{model}: {type(exc).__name__}")
    else:
        errors.append("thi\u1ebfu GEMINI_API_KEY")

    if not bad(groq_key):
        try:
            body = _http_json(
                "https://api.groq.com/openai/v1/chat/completions",
                {"Content-Type": "application/json", "Authorization": f"Bearer {groq_key}"},
                {
                    "model": "llama-3.3-70b-versatile",
                    "temperature": 0.7,
                    "response_format": {"type": "json_object"},
                    "messages": [{"role": "user", "content": prompt}],
                },
                (5, 30),
            )
            text = str(body["choices"][0]["message"]["content"] or "")
            result = normalize_script(_parse_script_json(text))
            result["model_used"] = "llama-3.3-70b-versatile"
            return result
        except Exception as exc:  # noqa: BLE001
            errors.append(f"groq: {type(exc).__name__}")

    if not bad(or_key):
        try:
            body = _http_json(
                "https://openrouter.ai/api/v1/chat/completions",
                {"Content-Type": "application/json", "Authorization": f"Bearer {or_key}"},
                {
                    "model": "openrouter/free",
                    "temperature": 0.7,
                    "messages": [{"role": "user", "content": prompt}],
                },
                (8, 40),
            )
            text = str(body["choices"][0]["message"]["content"] or "")
            result = normalize_script(_parse_script_json(text))
            result["model_used"] = "openrouter/free"
            return result
        except Exception as exc:  # noqa: BLE001
            errors.append(f"openrouter: {type(exc).__name__}")

    raise RuntimeError("AI vi\u1ebft k\u1ecbch b\u1ea3n th\u1ea5t b\u1ea1i (" + "; ".join(errors) + "). H\u00e3y th\u1eed l\u1ea1i ho\u1eb7c t\u1eaf\u1ed9 'AI vi\u1ebft k\u1ecbch b\u1ea3n'.")


def derive_slides_from_text(text: str) -> list[str]:
    """T\u1ef1 chia v\u0103n b\u1ea3n d\u00e1n tay th\u00e0nh 4-5 ti\u00eau \u0111\u1ec1 ng\u1eafn (<12 t\u1eeb)."""
    clean = clean_for_canvas(text)
    words = clean.split()
    if not words:
        return []
    sentences = [clean_for_canvas(s) for s in re.split(r"(?<=[.!?])\s+|\n+", text) if clean_for_canvas(s)]
    if len(sentences) >= 4:
        n = min(5, len(sentences))
        step = len(sentences) / n
        picks = [sentences[int(i * step)] for i in range(n)]
    else:
        n = 4
        size = max(1, -(-len(words) // n))
        picks = [" ".join(words[i * size:(i + 1) * size]) for i in range(n)]
        picks = [p for p in picks if p] or [" ".join(words[:MAX_SLIDE_WORDS])]
    slides = [" ".join(p.split()[:MAX_SLIDE_WORDS]) for p in picks]
    while len(slides) < 4:
        slides.append(slides[-1])
    return slides[:5]


async def create_video(content: str, use_ai: bool, voice_key: str) -> dict[str, Any]:
    content = (content or "").strip()
    if not content:
        raise ValueError("Vui l\u00f2ng nh\u1eadp n\u1ed9i dung \u0111\u1ec3 l\u00e0m video.")
    content = content[:MAX_INPUT_CHARS]

    model_used = ""
    if use_ai:
        script = await asyncio.to_thread(generate_script_with_ai, content)
        voice_script, slides, model_used = script["voice_script"], script["slides"], script["model_used"]
    else:
        voice_script = content
        slides = derive_slides_from_text(content)
        if not slides:
            raise ValueError("N\u1ed9i dung kh\u00f4ng c\u00f3 ch\u1eef h\u1ee3p l\u1ec7 \u0111\u1ec3 d\u1ef1ng slide.")

    built = await make_video(slides, voice_script, voice_key)
    return {
        "filename": built["filename"],
        "duration": built["duration"],
        "voice_script": voice_script,
        "slides": slides,
        "model_used": model_used or "Th\u1ee7 c\u00f4ng",
        "title": slides[0],
    }
