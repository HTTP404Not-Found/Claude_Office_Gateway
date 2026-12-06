"""上游回應的「人話提示」。

同一個上游錯誤會出現在兩個地方：
  * App 內的「測試連線」結果（需要完整、可操作的中文說明）
  * Office 外掛收到的 Gateway 錯誤訊息（只能放一句話的外掛視窗）

因此把判斷邏輯集中在這裡，兩邊共用，避免兩處說法不一致。
"""
from __future__ import annotations

import json
import re
from typing import Dict

# 給 Office 外掛看的短句（外掛的錯誤視窗只放得下一句話）
SHORT_HINTS: Dict[int, str] = {
    400: "請求內容不被上游接受",
    401: "金鑰無效或權限不足",
    402: "帳戶餘額不足（insufficient balance）",
    403: "權限不足",
    404: "路徑或模型不存在",
    429: "觸及速率限制或額度上限",
}


def body_mentions(body: str, *keywords: str) -> bool:
    """判斷上游回應內容是否提到某個關鍵字（不分大小寫）。"""
    text = (body or "").lower()
    return any(keyword in text for keyword in keywords)


def upstream_error_detail(body: str, limit: int = 120) -> str:
    """從上游回應中抽出「真正的原因」。

    MiniMax 等上游會把原因寫在 error.message（例如
    「invalid params, tool call result does not follow tool call (2013)」），
    只看狀態碼只會得到「請求內容不被上游接受」這種毫無頭緒的句子。
    """
    text = (body or "").strip()
    if not text:
        return ""
    message = ""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or error.get("type") or "")
        elif isinstance(error, str):
            message = error
        if not message:
            message = str(data.get("message") or "")
        if not message:
            base_resp = data.get("base_resp")
            if isinstance(base_resp, dict):
                message = str(base_resp.get("status_msg") or "")
    if not message:
        message = text
    message = re.sub(r"\s+", " ", message).strip()
    if len(message) > limit:
        message = message[:limit].rstrip() + "…"
    return message


def _already_covered(base: str, detail: str) -> bool:
    """摘要本身已經講到同一件事時，就不再重複附上上游原文。"""
    head = re.split(r"[(,]", detail, 1)[0].strip().lower()
    return bool(head) and head in base.lower()


def short_status_hint(status: int, body: str = "") -> str:
    """一句話的錯誤摘要（給 Office 外掛的錯誤視窗）。

    會把上游回應中的真正原因附在後面：外掛的錯誤視窗只放得下一句話，
    使用者要靠它才知道是「工具呼叫格式不對」還是「餘額不足」。
    """
    if status in SHORT_HINTS:
        base = SHORT_HINTS[status]
    elif status >= 500:
        base = "上游伺服器錯誤"
    else:
        base = "上游拒絕了這次請求"
    detail = upstream_error_detail(body)
    if detail and not _already_covered(base, detail):
        base = f"{base}（{detail}）"
    return base


def upstream_status_hint(status: int, body: str = "", region_hint: bool = True) -> str:
    """把上游的 HTTP 狀態轉成「下一步該做什麼」的提示。

    body 一定要帶進來：模型不存在與路徑不存在都是 404，
    只看狀態碼會把使用者引導去改錯的欄位（Base URL 明明是對的）。
    """
    if status == 400 and body_mentions(body, "model"):
        return "上游不接受這個模型。請確認「模型 ID」存在，且金鑰有權限使用它。"
    if status == 400 and body_mentions(body, "api key", "api_key", "authorization", "unauthorized"):
        return "上游拒絕了這組金鑰。請確認 API Key 是否完整貼上、是否已過期。"
    if status == 401:
        hint = "金鑰無效或權限不足。請確認 API Key 是否完整貼上、是否已過期。"
        if region_hint:
            hint += (" 中國區金鑰請搭配 https://api.minimaxi.com/anthropic，"
                     "國際區搭配 https://api.minimax.io/anthropic。")
        return hint
    if status == 402:
        hint = "上游回應 402：帳戶餘額不足（insufficient balance），請求被拒。"
        if body_mentions(body, "insufficient_balance", "insufficient balance",
                         "balance", "quota", "recharge"):
            hint += "請到 MiniMax 平台為此帳號儲值，或提高消費上限後再試。"
        else:
            hint += "請確認帳戶仍有可用餘額或額度。"
        return hint
    if status == 403:
        return "權限不足。請確認金鑰對應的帳號可以存取此模型。"
    if status == 404:
        if body_mentions(body, "model"):
            return ("模型不存在。請確認「模型 ID」欄位與上游提供的模型名稱一致"
                    "（可按「測試連線」先看模型清單）。")
        return "路徑不存在。Base URL 請填 base URL，不要多加 /v1 或 /v1/messages。"
    if status == 429:
        hint = "觸及速率限制或額度上限。請稍後再試，或檢查帳號額度。"
        if body_mentions(body, "rate limit", "rate_limit", "quota", "too many requests"):
            hint += " 上游已明確回報速率限制／額度不足。"
        return hint
    if status >= 500:
        return "上游伺服器錯誤。請稍後再試，或查看供應商狀態頁。"
    return "請確認 Base URL 與 API Key。"
