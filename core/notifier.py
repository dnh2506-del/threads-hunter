import html
import os
import re
from typing import Any

import requests
from dotenv import load_dotenv

load_dotenv()


def _truncate(text: str, max_len: int) -> str:
    clean = text.strip()
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


class TelegramNotifier:
    """Send hunted posts to Telegram with formatted HTML and quick /remix snippet."""

    def __init__(self) -> None:
        load_dotenv(override=True)
        self.token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.getenv("MY_CHAT_ID", "").strip()
        self._warned = False

    @property
    def is_configured(self) -> bool:
        return (
            bool(self.token)
            and bool(self.chat_id)
            and "your_telegram" not in self.token
            and "your_telegram" not in self.chat_id
        )

    def _build_remix_text(self, raw_content: str, max_len: int) -> str:
        remix_body = re.sub(r"\s+", " ", raw_content).strip()
        return _truncate(f"/remix {remix_body}", max_len)

    def format_post(self, post: dict[str, Any]) -> str:
        platform = html.escape(str(post.get("platform", "threads")).upper())
        category = html.escape(str(post.get("category", "MATCH")))
        author = html.escape(str(post.get("author") or "unknown"))
        likes = int(post.get("likes", 0))
        url = str(post.get("url") or "").strip()
        raw_content = str(post.get("content") or "").strip()
        keywords = post.get("matched_keywords") or []

        preview = html.escape(_truncate(raw_content, 800))
        remix_cmd = html.escape(self._build_remix_text(raw_content, 500))

        lines = [
            f"<b>🎯 [{platform}] {category}</b>",
            f"👤 <b>@{author}</b>  |  ❤️ <b>{likes:,}</b>",
        ]
        if keywords:
            kw_text = html.escape(", ".join(keywords))
            lines.append(f"🔎 <i>Từ khóa:</i> {kw_text}")

        lines.append("")
        lines.append(preview or "(Không có nội dung văn bản)")

        if url:
            safe_url = html.escape(url, quote=True)
            lines.append("")
            lines.append(f'🔗 <a href="{safe_url}">Xem bài gốc</a>')

        lines.append("")
        lines.append("⚡ <b>Copy ngay:</b>")
        lines.append(f"<pre>{remix_cmd}</pre>")
        return "\n".join(lines)

    def send_post(self, post: dict[str, Any]) -> bool:
        if not self.is_configured:
            if not self._warned:
                print(
                    "⚠️  Chưa cấu hình TELEGRAM_BOT_TOKEN hoặc MY_CHAT_ID trong file .env — bỏ qua gửi Telegram."
                )
                self._warned = True
            return False

        endpoint = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": self.format_post(post),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            resp = requests.post(endpoint, json=payload, timeout=15)
            resp.raise_for_status()
            return True
        except requests.RequestException as exc:
            print(f"❌ Lỗi gửi Telegram: {exc}")
            return False
