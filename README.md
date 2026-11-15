# Claude Office Gateway

讓 **Claude for Microsoft 365 外掛**（跑在 PowerPoint／Word／Excel 內的 WebView）
改用 **MiniMax 等 Anthropic 相容 API** 當推論後端的 macOS 桌面工具。

自帶 Python 與 Tcl/Tk，**不需要在 Mac 上另外安裝任何開發環境**；
打包成通用 App，**Apple Silicon 與 Intel Mac 都能執行**。

---

## 一、快速開始（本機）

1. 下載或複製 `Claude Office Gateway.app` 到「應用程式」。
2. 開啟 App →「API 設定」→ 新增一組設定：
   - **名稱**：例如 `MiniMax`
   - **Base URL**：`https://api.minimax.cn/anthropic`（依你的供應商而定，**不要加 `/v1`**）
   - **模型 ID**：例如 `MiniMax-M2.7`
   - **API Key**：貼上後按「儲存金鑰」
3. 到「連線與操作」頁，依序按：
   **產生憑證 → 安裝信任（系統金鑰鏈）→ 啟動 Gateway → 自我檢查**
4. 回到「總覽」頁，複製 **Gateway URL** 與 **Gateway Token**。
5. 在 Office 外掛的登入畫面選 **Cloud provider or gateway → Gateway**，
   貼上 Gateway URL（不含 `/v1`）與 Token。

---

## 二、換一台 Mac 重新安裝

這個 App 的設計前提就是「隨時可以在另一台 Mac 重新安裝」。

### 2.1 舊 Mac：匯出設定

「一般設定」→「匯出設定（給另一台 Mac 用）」→ 存成 `.json`。

這個檔案**不含任何 API 金鑰**（金鑰存在 macOS Keychain，本來就不該跨機器搬運）。

### 2.2 新 Mac：安裝 App

使用 `dist/` 產生的可攜安裝包：

```
Claude Office Gateway-可攜安裝包-YYYYMMDD.zip
```

解壓縮後雙擊 **「安裝 Claude Office Gateway.command」**，再從「應用程式」開啟。

> 若 macOS 顯示「無法驗證開發者」：這個 App 沒有 Apple 官方簽章與公證（自行開發的工具）。
> 安裝腳本已自動清除下載隔離標記；仍被擋的話，按住 Control 點擊 App →「打開」→「打開」，
> 或到「系統設定 → 隱私權與安全性」按「仍要打開」。

### 2.3 新 Mac：搬移設定

「一般設定」→「從其他 Mac 搬移設定」→ 選那個 `.json`。
App 會先顯示預覽（來源機器、幾組設定、會做哪些事），確認後才套用。

搬移後 App 會：

| 項目 | 會不會跟著搬 | 說明 |
| --- | --- | --- |
| API 設定（Base URL、模型、格式） | ✅ 會 | |
| 一般設定（連接埠、監聽模式、來源限制、模型對照） | ✅ 會 | |
| HTTPS 憑證 | 🔄 自動重新產生 | 憑證的 SAN 綁定區網 IP，舊機的 IP 對新機沒用 |
| 憑證信任 | ❌ 要重做一次 | 新憑證要重新安裝信任 |
| API Key | ❌ 要重新輸入 | Keychain 內容不跨機器，刻意如此 |

### 2.4 新 Mac：重做憑證信任

到「連線與操作」頁 →「安裝信任（系統金鑰鏈）」→ 輸入 Mac 密碼。
然後重新啟動 Gateway，把新的 Gateway URL（IP 變了）填回 Office 外掛。

### 2.5 舊 Mac：清除

「一般設定」→「解除安裝」→ 移除 Keychain 項目、憑證信任與資料夾。
再把 `Claude Office Gateway.app` 拖進垃圾桶即可。

---

## 三、為什麼一定要 HTTPS 與區網 IP

這是實測結果，不是推測：

1. Office 外掛的 WebView 來自 `https://pivot.claude.ai`，屬於**跨來源**請求。
2. **混合內容限制**：WebView 會擋掉從 HTTPS 頁面發出的 HTTP 請求 → Gateway 必須是 HTTPS。
3. **loopback 封鎖**：WebView 連不到 `127.0.0.1` → Gateway 必須監聽 `0.0.0.0`
   並用區網 IP 當位址，例如 `https://192.168.0.54:8443`。
4. **憑證 SAN**：自簽憑證的 `subjectAltName` 必須包含該區網 IP，
   否則 WebView 直接判定憑證不符而拒絕連線。
5. **CORS 預檢**：MiniMax 端點的 `Access-Control-Allow-Headers`
   沒有列出 `x-api-key` / `anthropic-version` / `anthropic-beta`，
   所以預檢會失敗 → 這是 Gateway 存在的最主要理由：
   Gateway 替 MiniMax 補齊這些標頭。

詳細證據見 [`docs/01-對話分析.md`](docs/01-對話分析.md)。

---

## 四、模型名稱對照

外掛端只認得 Claude 系列模型名稱（`claude-sonnet-4-6` 等），
且官方文件寫明 **Custom model names — Not configurable in v1**，
所以對照必須在 Gateway 端做。

「一般設定 → 模型名稱對照」把外掛名稱映射到上游實際模型；
留空「上游實際模型」時會自動使用該組 API 設定的 Model ID。

`GET /v1/models` 只公布外掛端看得到的名稱，不會洩漏上游模型名稱。

---

## 五、從程式碼自行打包

```sh
# 只打包本機架構
python3 scripts/build_app.py

# 通用版（Apple Silicon + Intel），並輸出 DMG
python3 scripts/build_app.py --arch both --dmg

# 產生可攜安裝包（zip，含一鍵安裝腳本）
sh scripts/make_portable_bundle.sh

# 安裝到 /Applications
sh scripts/install_app.sh
```

`build_app.py` 會下載 `astral-sh/python-build-standalone` 的官方預編譯 Python，
並用官方 `SHA256SUMS` 驗證檢查碼後才解壓。

---

## 六、執行測試

```sh
python3 -m unittest discover -s tests          # 全部 132 項
python3 -m unittest tests.test_acceptance -v   # 只跑驗收測試
```

測試涵蓋：CORS 與預檢、token 認證、IP 白名單、上游轉送、`anthropic-version` 透傳、
模型映射、SSE 串流、OpenAI 格式轉換與 501、連接埠衝突、Keychain CRUD、
設定儲存與正規化、匯出不含金鑰、機器辨識、憑證 SAN 覆蓋與重生、日誌遮罩、
有效／無效 API Key、錯誤 Base URL、模型不存在、逾時、斷線、速率限制，
以及 App 退出後的清理（不殘留背景程序、連接埠確實釋放）。

驗收測試會在 `127.0.0.1` 上真的起一個 HTTP 伺服器當上游，
用真實的 TCP 連線送出請求，因此連線逾時、對方拒絕連線、
中途斷線等情境都是真的發生，不是模擬回傳值。

---

## 七、安全設計

- **API Key 只存 macOS Keychain**，設定檔裡只留 `key_account` 引用名稱。
- **設定匯出不含金鑰**（已由測試驗證）。
- **Gateway Token** 與上游金鑰是兩回事：外掛拿到的是 Gateway Token；
  轉送上游時外掛帶來的認證標頭一律先移除，Gateway Token 不會外流到上游服務。
- **日誌遮罩**：`Bearer …`、`x-api-key` 等樣式的秘密在寫入日誌前就被遮罩；
  文字診斷檔同樣會遮罩。
- **預設只允許 `https://pivot.claude.ai` 來源**，可再收窄到指定 IP。
- **解除安裝**會一併清掉 Keychain 項目與憑證信任。
- **日誌與匯出**：文字與 JSON 兩種診斷匯出都會先遮罩金鑰才輸出。

架構細節見 [`docs/02-架構與安全.md`](docs/02-架構與安全.md)；
實際驗證結果與尚未驗證的項目見 [`docs/03-交付報告.md`](docs/03-交付報告.md)。

---

## 八、已知限制

- 僅支援 macOS 11 以上。
- OpenAI 相容上游的轉換器只支援純文字；影像、thinking 區塊、tool_use
  會明確回 501 而不是靜默降級。
- App 為 ad-hoc 簽章、未經 Apple 公證，首次開啟需要上述手動放行步驟。
- 區域網路模式會監聽 `0.0.0.0`，只適合在家中／辦公室等受信任網路使用。
