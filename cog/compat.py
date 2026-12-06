"""把 Office 外掛的 Anthropic 格式請求，整理成 MiniMax 等上游吃得下的形狀。

MiniMax 的 Anthropic 相容端點比 Anthropic 本體嚴格，下列兩種結構會被它整個
請求拒絕（HTTP 400、invalid params, ... (2013)）：

1. 工具沒有 input_schema
   Anthropic 的內建工具（computer_20241022 / text_editor_20250124 /
   bash_20250124 等）本來就不帶 input_schema，MiniMax 看到的是「空函式參數」，
   回 function parameters is empty，整次請求直接失敗。

2. 工具呼叫的配對斷掉
   tool_result 找不到對應的 tool_use（tool result's tool id(...) not found），
   或 tool_use 沒有後續的 tool_result
   （tool call result does not follow tool call），MiniMax 同樣整包拒絕。

設計原則：**只在上游明確抱怨時才修**。
Gateway 先照原樣送出；只有上游回 400 且訊息指向上面兩種情況時，才套用對應的
修正並重試一次。因此上游本來就接受的請求完全不會被更動，也沒有「默默改掉
對話內容」的風險。

修正本身也很保守：不刪任何內容，無法配對的區塊轉成文字，資訊留在對話裡；
每一處調整都會回報，交給 Gateway 寫進日誌。

實測（2026-12-06，MiniMax api.minimax.cn/anthropic）：
  * tools: [{"type": "text_editor_20250124", ...}]
    → 400 function parameters is empty
  * assistant 有 tool_use 但下一則 user 訊息沒有 tool_result
    → 400 tool call result does not follow tool call
  * user 訊息有 tool_result 但前面沒有對應的 tool_use
    → 400 tool result's tool id(...) not found
  * tools: [{"type": "web_search_20250305", ...}]（沒有 input_schema）
    → 200（上游自己認得這個內建工具，不需要補 schema）
"""
from __future__ import annotations

import copy
import json
from typing import Any, Dict, List, Optional, Tuple

# 修正種類
REPAIR_TOOL_SCHEMA = "tool_schema"   # 工具缺 input_schema
REPAIR_TOOL_PAIRING = "tool_pairing"  # tool_use / tool_result 配對斷掉
REPAIR_THINKING = "thinking"         # thinking.type="disabled" 被上游拒絕
REPAIR_KINDS = (REPAIR_TOOL_SCHEMA, REPAIR_TOOL_PAIRING, REPAIR_THINKING)

# 工具缺少 input_schema 時補上的最小 schema：允許任何物件型參數。
EMPTY_SCHEMA: Dict[str, Any] = {"type": "object", "properties": {}}


def detect_repair_kind(body: str) -> str:
    """從上游的錯誤訊息判斷需要哪一種修正；不需要修正時回傳空字串。"""
    text = (body or "").lower()
    if not text:
        return ""
    if "function parameters is empty" in text:
        return REPAIR_TOOL_SCHEMA
    if "not follow tool call" in text:
        return REPAIR_TOOL_PAIRING
    if "tool result" in text and "not found" in text:
        return REPAIR_TOOL_PAIRING
    if "requires adaptive thinking" in text or "thinking.type" in text:
        return REPAIR_THINKING
    return ""


def _blocks(content: Any) -> Optional[List[Any]]:
    """回傳 content 裡的區塊陣列；不是陣列（例如純字串）時回傳 None。"""
    if isinstance(content, list):
        return content
    return None


def _tool_text(block: Dict[str, Any], kind: str) -> Dict[str, Any]:
    """把無法配對的工具區塊轉成一段文字（保留資訊，不刪除）。"""
    if kind == "tool_use":
        name = str(block.get("name") or "未命名工具")
        raw_input = block.get("input")
        detail = ""
        if raw_input not in (None, {}, ""):
            try:
                detail = json.dumps(raw_input, ensure_ascii=False)[:400]
            except (TypeError, ValueError):
                detail = str(raw_input)[:400]
        text = f"（未完成的工具呼叫：{name}，已由 Gateway 轉成文字記錄）"
        if detail:
            text += f" 參數：{detail}"
        return {"type": "text", "text": text}

    tool_id = str(block.get("tool_use_id") or "無 id")
    content_value = block.get("content")
    text = f"（找不到對應工具呼叫的結果：{tool_id}，已由 Gateway 轉成文字記錄）"
    if isinstance(content_value, str) and content_value.strip():
        text += f" 內容：{content_value[:400]}"
    elif isinstance(content_value, list):
        pieces = []
        for item in content_value:
            if isinstance(item, dict) and item.get("type") == "text":
                pieces.append(str(item.get("text") or ""))
        joined = "".join(pieces).strip()
        if joined:
            text += f" 內容：{joined[:400]}"
    return {"type": "text", "text": text}


def _repair_tools(payload: Dict[str, Any], notes: List[str]) -> None:
    """替缺少 input_schema 的工具補上最小 schema。"""
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if isinstance(tool.get("input_schema"), dict) and tool.get("input_schema"):
            continue
        tool["input_schema"] = copy.deepcopy(EMPTY_SCHEMA)
        label = str(tool.get("name") or tool.get("type") or "未命名工具")
        notes.append(f"已替工具「{label}」補上空的 input_schema")


def _repair_messages(messages: List[Any], notes: List[str]) -> None:
    """修好 tool_use / tool_result 的配對關係。"""
    # tool_use 出現在哪一則訊息裡
    use_owner: Dict[str, int] = {}
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for block in _blocks(message.get("content")) or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool_id = str(block.get("id") or "")
                if tool_id:
                    use_owner[tool_id] = index

    # 1) tool_result 必須對應到「更早」的 tool_use
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        blocks = _blocks(message.get("content"))
        if blocks is None:
            continue
        kept: List[Any] = []
        changed = False
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tool_id = str(block.get("tool_use_id") or "")
                owner = use_owner.get(tool_id)
                if owner is None or owner >= index:
                    kept.append(_tool_text(block, "tool_result"))
                    changed = True
                    notes.append(f"已把找不到對應 tool_use 的 tool_result（{tool_id or '無 id'}）轉成文字")
                    continue
            kept.append(block)
        if changed:
            message["content"] = kept

    # 2) tool_use 必須有下一則 user 訊息裡對應的 tool_result
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        blocks = _blocks(message.get("content"))
        if blocks is None:
            continue
        answered: set = set()
        for nxt in messages[index + 1:]:
            if not isinstance(nxt, dict) or nxt.get("role") != "user":
                break
            for block in _blocks(nxt.get("content")) or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    answered.add(str(block.get("tool_use_id") or ""))
        kept = []
        changed = False
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool_id = str(block.get("id") or "")
                if tool_id not in answered:
                    kept.append(_tool_text(block, "tool_use"))
                    changed = True
                    notes.append(f"已把沒有後續 tool_result 的 tool_use（{tool_id or '無 id'}）轉成文字")
                    continue
            kept.append(block)
        if changed:
            message["content"] = kept


def _repair_thinking(payload: Dict[str, Any], notes: List[str]) -> None:
    """上游要求「一定要開思考」時，移除 thinking.type="disabled"。

    MiniMax 的所有模型都強制 adaptive thinking：送 thinking.type="disabled"
    會被整個拒絕（invalid params, model "MiniMax-M4" requires adaptive thinking）。
    移除整個 thinking 欄位後，上游會套用自己的預設（照樣會思考，但請求不再
    明說「不要思考」），這是唯一能讓請求通過的最小改動。
    """
    thinking = payload.get("thinking")
    if not isinstance(thinking, dict):
        return
    if str(thinking.get("type") or "") != "disabled":
        return
    payload.pop("thinking", None)
    notes.append("上游要求必須開啟思考模式，已移除 thinking.type=disabled")


def repair_anthropic_payload(payload: Dict[str, Any],
                              kinds: Tuple[str, ...] = REPAIR_KINDS) -> Tuple[Dict[str, Any], List[str]]:
    """整理 Anthropic 格式的請求，回傳 (整理後的 payload, 調整說明)。

    kinds 可以指定只套用其中一種修正，讓呼叫端能「照上游的抱怨」精準修補。
    """
    notes: List[str] = []
    if not isinstance(payload, dict):
        return payload, notes

    repaired = copy.deepcopy(payload)
    if REPAIR_TOOL_SCHEMA in kinds:
        _repair_tools(repaired, notes)
    if REPAIR_TOOL_PAIRING in kinds:
        messages = repaired.get("messages")
        if isinstance(messages, list):
            _repair_messages(messages, notes)
    if REPAIR_THINKING in kinds:
        _repair_thinking(repaired, notes)

    return repaired, notes
