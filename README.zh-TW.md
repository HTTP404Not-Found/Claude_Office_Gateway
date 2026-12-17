# Claude Office Gateway

> 繁體中文版說明文件。英文版請見 [README.md](README.md)。
> This is the Traditional Chinese version — see [README.md](README.md) for English.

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

## 五、上游相容性修正與錯誤診斷

第三方 Anthropic 相容端點（MiniMax 為例）比 Anthropic 本體嚴格，
外plug送來的請求有時會被整包拒絕（HTTP 400）。Gateway 的處理原則是
**先照原樣送出，只有上游明確抱怨時才做對應的修正並重試一次**，
因此上游本來就接受的請求完全不會被更動，也沒有「默默改掉對話內容」的風險。

### 5.1 會被上游拒絕的三種結構（皆實測確認）

| 請求內容 | 上游回應 | Gateway 的處理 |
| --- | --- | --- |
| `thinking.type="disabled"` | 400 requires adaptive thinking | 移除 thinking 欄位後重試 |
| 工具缺 `input_schema` | 400 function parameters is empty | 補上最小 input_schema 後重試 |
| `tool_use` / `tool_result` 配對斷掉 | 400 tool call result does not follow tool call | 無法配對的區塊轉成文字後重試 |

MiniMax 的所有模型（含 MiniMax-M4、MiniMax-M3.1-Flash）都強制 adaptive thinking，
所以「關閉思考」一定會被拒絕；Office 外plug預設就是送「關閉思考」——
這是最常見的一種 400。

修正不刪任何內容（無法配對的區塊轉成文字，資訊留在對話裡），
而且每一處調整都會寫進「診斷與日誌」，不做靜默修改。

副作用：移除 thinking 之後，上游會照樣回傳 thinking 區塊，
Office 外plug可能會把思考內容顯示出來。這是上游的限制，沒有兩全的作法。

### 5.2 錯誤訊息現在看得到真正原因

以前外plug只會顯示「請求內容不被上游接受」，使用者無從判斷該改哪裡。現在：

- 外plug的錯誤視窗會帶到上游原文，例如：
  `上游回應 400：請求內容不被上游接受（invalid params, model "MiniMax-M4" requires adaptive thinking...）`
- 「診斷與日誌」頁會記錄上游回應原文、實際使用的模型、每筆耗時（duration_ms），
  以及為了相容性做過的修正。

### 5.3 改了設定會立刻套用

在「API 設定」存檔、或切換使用中的設定之後，執行中的 Gateway 會自動重新啟動並套用
新的 Base URL／模型／逾時。少了這一段，設定改了 Gateway 還是照舊的上游在跑，
症狀是「改了模型卻沒反應」——上游收到舊的模型名而回 400，而且很難看出來。

---

## 六、遇到問題時怎麼查

1. **先看「診斷與日誌」頁**：每筆請求都有狀態、耗時（duration_ms）、
   實際使用的模型、上游回應原文。400 的真正原因就在那裡。
2. 外plug顯示「請求內容不被上游接受」時，看日誌的錯誤欄位：
   - 帶到 `requires adaptive thinking`：外plug送「關閉思考」，被上游拒絕。
     Gateway 會自動移除 thinking 後重試；若仍失敗，看有沒有其他錯誤。
   - 帶到 `function parameters is empty` 或 `tool call result does not follow tool call`：
     工具呼叫結構的問題，Gateway 也會自動修好並重試。
   - 帶到 `unknown model`：模型名不對，請用「測試連線」看上游實際支援的模型名。
3. **改了模型卻沒反應**：看日誌的「模型 X → Y」是不是你設的那個；
   若不是，App 沒啟動或設定沒存檔。
4. **連線問題（Connection error）**：HTTPS 憑證是否已安裝信任、
   監聽模式是否為「區域網路」、Gateway 是否仍在執行。

---

## 七、從程式碼自行打包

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

## 八、執行測試

```sh
python3 -m unittest discover -s tests          # 全部 201 項
python3 -m unittest tests.test_acceptance -v   # 只跑驗收測試
```

測試涵蓋：CORS 與預檢、token 認證、IP 白名單、上游轉送、`anthropic-version` 透傳、
模型映射、SSE 串流、OpenAI 格式轉換與 501、連接埠衝突、Keychain CRUD、
設定儲存與正規化、匯出不含金鑰、機器辨識、憑證 SAN 覆蓋與重生、日誌遮罩、
有效／無效 API Key、錯誤 Base URL、模型不存在、逾時、斷線、速率限制，
以及 App 退出後的清理（不殘留背景程序、連接埠確實釋放）。

另外涵蓋上游相容性修正：只有上游明確抱怨時才修補並重試一次、
上游接受時請求完全不被更動、每次修正都寫進日誌，以及上游錯誤原文
是否確實出現在外plug可見的訊息與日誌紀錄中。

驗收測試會在 `127.0.0.1` 上真的起一個 HTTP 伺服器當上游，
用真實的 TCP 連線送出請求，因此連線逾時、對方拒絕連線、
中途斷線等情境都是真的發生，不是模擬回傳值。

---

## 九、安全設計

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

## 十、已知限制

- 僅支援 macOS 11 以上。
- OpenAI 相容上游的轉換器只支援純文字；影像、thinking 區塊、tool_use
  會明確回 501 而不是靜默降級。
- App 為 ad-hoc 簽章、未經 Apple 公證，首次開啟需要上述手動放行步驟。
- 區域網路模式會監聽 `0.0.0.0`，只適合在家中／辦公室等受信任網路使用。
