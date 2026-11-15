"""Claude Office Gateway — 讓 Claude for Microsoft 365 外掛接上 Anthropic 相容的第三方 API。

套件分層：
    models / config : 資料模型與設定儲存（不含機密）
    keychain       : macOS Keychain 存取（API Key 與 Gateway token）
    certs / netinfo: 自簽憑證與網路資訊
    upstream       : 上游 Anthropic 相容端點客戶端（含 SSE 直通）
    gateway        : 本機 Gateway HTTP 伺服器（CORS、token、模型映射）
    diagnostics    : 請求日誌與去識別化診斷
    tester         : 連線測試與錯誤分類
    app            : Tkinter 圖形介面
"""

__version__ = "1.0.0"
__all__ = ["__version__"]
