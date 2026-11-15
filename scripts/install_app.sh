#!/bin/sh
# 把打包好的 .app 安裝到「應用程式」。
#
# 處理兩種在跨機重裝時常見的狀況：
#   1. 舊版本還在執行 → 先關閉，否則 macOS 不允許完整替換套件（會出現 Operation not permitted）
#   2. App 帶有下載隔離標記 → 清除後未公證的 App 才能直接開啟
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="Claude Office Gateway"
SRC="$ROOT/dist/$APP_NAME.app"
DEST="/Applications/$APP_NAME.app"

if [ ! -d "$SRC" ]; then
  echo "找不到 $SRC" >&2
  echo "請先執行：python3 scripts/build_app.py --arch both --dmg" >&2
  exit 1
fi

# 1) 若舊版本正在執行，先關閉
if pgrep -f "$DEST/Contents/Resources/runtime" >/dev/null 2>&1; then
  echo "偵測到舊版本正在執行，先關閉…"
  osascript -e "tell application \"$APP_NAME\" to quit" >/dev/null 2>&1 || true
  sleep 2
  pkill -f "$DEST/Contents/Resources/runtime" >/dev/null 2>&1 || true
  sleep 1
fi

# 2) 移除舊版本
if [ -d "$DEST" ]; then
  echo "移除舊版本…"
  rm -rf "$DEST"
fi

# 3) 安裝
echo "安裝到 $DEST"
cp -R "$SRC" "$DEST"

# 4) 解除隔離標記（未經 Apple 公證的 App 沒有這個會被 Gatekeeper 擋住）
xattr -dr com.apple.quarantine "$DEST" 2>/dev/null || true

# 5) 驗證簽章與架構
echo ""
echo "安裝完成。"
echo ""
if command -v codesign >/dev/null 2>&1; then
  codesign -dv "$DEST" >/dev/null 2>&1 && echo "　✓ 簽章狀態正常（ad-hoc，未經 Apple 公證）" || echo "　✗ 簽章檢查未通過"
fi
if [ -d "$DEST/Contents/Resources/runtime/arm64" ] && [ -d "$DEST/Contents/Resources/runtime/x86_64" ]; then
  echo "　✓ 通用版：同時支援 Apple Silicon 與 Intel Mac"
else
  echo "　! 只包含單一架構的 runtime"
fi
echo ""
echo "下一步：從「應用程式」打開 ${APP_NAME}。"
echo "若出現「無法驗證開發者」，按住 Control 點擊 App →「打開」→「打開」。"
