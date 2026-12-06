import sys

from core.browser import open_browser
from core.notifier import TelegramNotifier
from core.storage import Storage
from platforms.threads import THREADS_URL, ThreadsHunter


def _enable_utf8_console() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def login_threads() -> None:
    print("\n🔐 Đang mở trình duyệt Chromium để đăng nhập Threads...")
    print("👉 Hãy đăng nhập tài khoản Threads trên cửa sổ vừa mở.")
    print("👉 Đăng nhập xong, quay lại đây và nhấn Enter để lưu phiên (browser_profile/).\n")

    with open_browser(headless=False) as page:
        page.goto(THREADS_URL, wait_until="domcontentloaded", timeout=45_000)
        input("✅ Nhấn Enter sau khi bạn đã đăng nhập xong để đóng trình duyệt: ")

    print("💾 Đã lưu phiên đăng nhập vào thư mục browser_profile/!\n")


def run_threads_hunt() -> None:
    raw_scrolls = input("🔢 Nhập số lần cuộn (mặc định 10): ").strip()
    if not raw_scrolls:
        scrolls = 10
    elif raw_scrolls.isdigit() and int(raw_scrolls) > 0:
        scrolls = int(raw_scrolls)
    else:
        print("⚠️  Giá trị không hợp lệ, dùng mặc định 10 lần cuộn.")
        scrolls = 10

    hunter = ThreadsHunter()
    notifier = TelegramNotifier()
    stats = {"new": 0, "duplicate": 0, "sent": 0}

    with Storage() as storage, open_browser(headless=False) as page:

        def handle_match(post: dict) -> None:
            if not storage.save_post(post):
                stats["duplicate"] += 1
                return

            stats["new"] += 1
            snippet = post["content"].replace("\n", " ")[:75]
            print(f"  🎯 [{post['category']}] @{post['author']} (❤️ {post['likes']:,}): {snippet}...")

            if notifier.send_post(post):
                stats["sent"] += 1
                print("     ✈️  Đã gửi về Telegram.")

        print(f"\n🚀 Bắt đầu săn bài trên Threads ({scrolls} lần cuộn)...\n")
        try:
            hunter.hunt(page, scrolls=scrolls, on_match=handle_match)
        except KeyboardInterrupt:
            print("\n⏹️  Đã dừng sớm theo yêu cầu của bạn.")

    print("\n" + "=" * 52)
    print(
        f"📊 Tổng kết: {stats['new']} bài mới | "
        f"{stats['sent']} đã gửi Telegram | "
        f"{stats['duplicate']} trùng lặp (bỏ qua)"
    )
    print("=" * 52 + "\n")


def main() -> None:
    _enable_utf8_console()

    while True:
        print("=" * 52)
        print("            🧵 THREADS HUNTER (CORE)")
        print("=" * 52)
        print("  [1] Mở trình duyệt đăng nhập Threads (lần đầu)")
        print("  [2] Bắt đầu săn bài viral & nỗi đau -> Telegram")
        print("  (Nhấn Enter trống hoặc Ctrl+C để thoát)")
        print("-" * 52)

        try:
            choice = input("👉 Chọn chức năng (1 hoặc 2): ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\n👋 Tạm biệt!")
            break

        if choice == "1":
            login_threads()
        elif choice == "2":
            run_threads_hunt()
        elif choice == "":
            print("👋 Tạm biệt!")
            break
        else:
            print("⚠️  Vui lòng chỉ nhập 1 hoặc 2.\n")


if __name__ == "__main__":
    main()
