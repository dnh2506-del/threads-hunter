from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from playwright.sync_api import Page, sync_playwright

DEFAULT_PROFILE_DIR = Path("C:/threads_profile")


@contextmanager
def open_browser(
    profile_dir: Path | str = DEFAULT_PROFILE_DIR,
    headless: bool = False,
) -> Iterator[Page]:
    """Open Chrome (fallback to Chromium) with a persistent profile to keep login sessions."""
    profile_path = Path(profile_dir)
    profile_path.mkdir(parents=True, exist_ok=True)

    launch_kwargs = {
        "user_data_dir": str(profile_path),
        "headless": headless,
        "viewport": {"width": 1280, "height": 860},
        "locale": "vi-VN",
        "chromium_sandbox": True,
        "ignore_default_args": ["--enable-automation"],
    }

    with sync_playwright() as p:
        try:
            context = p.chromium.launch_persistent_context(
                channel="chrome",
                **launch_kwargs,
            )
        except Exception:
            print("⚠️  Không tìm thấy Chrome trên máy, chuyển sang dùng Chromium mặc định.")
            context = p.chromium.launch_persistent_context(**launch_kwargs)
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(30_000)
        try:
            yield page
        finally:
            try:
                context.close()
            except Exception:
                pass
