#!/bin/sh
# 產生「跨機安裝包」：一個 zip，拿到另一台 Mac 解壓後雙擊「安裝 Claude Office Gateway.command」即可。
#
# 為什麼需要這個：
#   * App 內附 Python + Tcl/Tk，換機器不需要先裝任何開發環境
#   * 內含 arm64 與 x86_64 兩套 runtime，Apple Silicon 與 Intel Mac 都能跑
#   * 未做 Apple 正式簽章與公證，直接打開會被 Gatekeeper 擋；安裝腳本會自動處理
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="Claude Office Gateway"
SRC="$ROOT/dist/$APP_NAME.app"
OUT="$ROOT/dist"
STAMP="$(date +%Y%m%d)"
BUNDLE="$OUT/$APP_NAME-可攜安裝包-$STAMP"
ZIP="$OUT/$APP_NAME-可攜安裝包-$STAMP.zip"

if [ ! -d "$SRC" ]; then
  echo "找不到 ${SRC}，請先執行：python3 scripts/build_app.py --arch both --dmg" >&2
  exit 1
fi

rm -rf "$BUNDLE" "$ZIP"
mkdir -p "$BUNDLE"

# 1) App 本體
cp -R "$SRC" "$BUNDLE/$APP_NAME.app"

# 2) 一鍵安裝腳本（雙擊即可執行）
cat > "$BUNDLE/安裝 $APP_NAME.command" <<'INSTALLER'
#!/bin/sh
# 把 Claude Office Gateway 安裝到「應用程式」，並處理 macOS 的未公證 App 封鎖。
set -e
cd "$(dirname "$0")"
APP="Claude Office Gateway.app"
DEST="/Applications/$APP"

if [ ! -d "$APP" ]; then
  echo "找不到 $APP" >&2
  exit 1
fi

echo "正在安裝到 /Applications ..."
rm -rf "$DEST"
cp -R "$APP" "$DEST"

# 解除隔離標記：未經 Apple 公證的 App 直接打開會被 Gatekeeper 擋住。
xattr -dr com.apple.quarantine "$DEST" 2>/dev/null || true

# 嘗試移除 App 本身的下載隔離標記
xattr -d com.apple.quarantine "$DEST" 2>/dev/null || true

echo ""
echo "安裝完成！"
echo ""
echo "接下來請到「應用程式」打開 ${APP}。"
echo "若仍出現「無法驗證開發者」："
echo "  1. 在 Finder 中按住 Control 點擊 App → 選「打開」→ 再按一次「打開」"
echo "  2. 或到「系統設定 → 隱私權與安全性」捲到最下方按「仍要打開」"
echo ""
read -r -p "按 Enter 關閉此視窗…" _
INSTALLER
chmod +x "$BUNDLE/安裝 $APP_NAME.command"

# 3) 解除安裝腳本
cat > "$BUNDLE/解除安裝.command" <<'UNINSTALLER'
#!/bin/sh
# 從「應用程式」移除 App。設定與金鑰請先在 App 內的「一般設定 → 解除安裝」清除。
APP="/Applications/Claude Office Gateway.app"
if [ -d "$APP" ]; then
  rm -rf "$APP"
  echo "已移除 $APP"
else
  echo "未找到 $APP"
fi
read -r -p "按 Enter 關閉此視窗…" _
UNINSTALLER
chmod +x "$BUNDLE/解除安裝.command"

# 4) 快速說明
cat > "$BUNDLE/安裝說明.txt" <<'README'
Claude Office Gateway —— 跨 Mac 安裝說明
==========================================

一、這台 Mac 需要什麼？
   不用裝 Python、也不用裝任何開發工具。
   App 內含 Python 3.12 與 Tcl/Tk 9.0，Apple Silicon 與 Intel Mac 都能執行。

二、怎麼安裝？
   1. 解壓縮本資料夾
   2. 雙擊「安裝 Claude Office Gateway.command」
   3. 到「應用程式」打開「Claude Office Gateway」

三、第一次開啟可能會看到「無法驗證開發者」
   這個 App 沒有 Apple 官方簽章與公證（是自行開發的工具）。
   解法：
     • 安裝腳本已經自動清除下載隔離標記，多數情況下直接開啟即可
     • 若仍被擋：按住 Control 點擊 App →「打開」→「打開」
     • 或到「系統設定 → 隱私權與安全性」按「仍要打開」

四、怎麼把舊 Mac 的設定搬過來？
   1. 在舊 Mac：開啟 App →「一般設定」→「匯出設定（給另一台 Mac 用）」
      會產生一個 .json 檔（不含 API 金鑰）
   2. 把這個 .json 檔複製到新 Mac（AirDrop / USB / 雲端皆可）
   3. 在新 Mac：開啟 App →「一般設定」→「從其他 Mac 搬移設定」→ 選該 .json
   4. App 會自動依新機的區網 IP 重新產生 HTTPS 憑證
   5. 到「API 設定」頁重新輸入各組 API Key
      （金鑰存在舊機器的 Keychain，無法跨機器搬運，這是刻意的安全設計）

五、搬機後要記得做的事
   1. 到「連線與操作」頁重新安裝憑證信任
      （憑證是綁機器的，新機必須重新信任一次）
   2. Gateway URL 會變成新機的 IP，Office 外掛要改填新網址
   3. 若舊機與新機在同一個區網，可把舊機的 Gateway 關掉避免混淆
README

# 5) 打包成 zip
cd "$OUT"
ditto -c -k --sequesterRsrc --keepParent "$BUNDLE" "$ZIP"

echo ""
echo "已產生可攜安裝包："
echo "  $BUNDLE"
echo "  $ZIP"
echo ""
du -sh "$BUNDLE" "$ZIP"
