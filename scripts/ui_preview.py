#!/usr/bin/env python3
"""開發用：開啟指定分頁，方便截圖檢查版面（不會打包進 App）。

用法：
    python3 scripts/ui_preview.py            # 依序循環各頁
    python3 scripts/ui_preview.py settings   # 停在指定頁面

注意：從終端機直接執行時，macOS 深色模式會讓 Tk 原生的 tk.Text 元件
      渲染成黑底（正式 App 以 NSRequiresAquaSystemAppearance 固定淺色外觀，
      不會有這個現象）。要檢查實際外觀請用安裝後的 App。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cog.app import MainWindow  # noqa: E402

PAGES = ["overview", "api", "workflow", "diagnostics", "settings"]


def main() -> int:
    fixed = sys.argv[1] if len(sys.argv) > 1 else ""
    scroll = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    win = MainWindow()
    win.geometry("1140x780+40+40")

    if fixed:
        win.show_page(fixed)
        win.title(f"Claude Office Gateway — {fixed}")

        def apply_scroll():
            page = win._pages.get(fixed)
            if page is not None and scroll:
                page.canvas.yview_scroll(scroll, "units")
            win.lift()

        win.after(600, apply_scroll)
    else:
        state = {"i": 0}

        def step():
            key = PAGES[state["i"] % len(PAGES)]
            win.show_page(key)
            win.title(f"Claude Office Gateway — {key}")
            state["i"] += 1
            win.after(2500, step)

        win.after(500, step)
    win.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
