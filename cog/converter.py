"""Anthropic Messages ↔ OpenAI Chat Completions 協定轉換。

Office 外掛只講 Anthropic 協定。若上游是 OpenAI 相容服務，就必須轉換。

**支援範圍（明確界定）**
  支援：純文字訊息、system 提示、max_tokens、temperature、串流、非串流。
  不支援（會回傳 501 並說明原因）：
    - 影像 / 檔案等非文字內容區塊
    - 工具呼叫（tool_use / tool_result / tools 參數）
    - thinking / reasoning 區塊
    - OpenAI 回應中的 tool_calls 欄位
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterator, List

SUPPORTED_SCOPE = "純文字訊息（system / user / assistant）"


class ConversionError(Exception):
    """無法轉換時拋出；status 固定為 501（Not Implemented）。"""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail
        self.status = 501


def _text_from_blocks(content: Any, field: str) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts: List[str] = []
        for block in content:
            if not isinstance(block, dict):
                raise ConversionError(f"{field} 含有無法處理的內容區塊。")
            block_type = block.get("type")
            if block_type == "text":
                texts.append(str(block.get("text", "")))
            elif block_type == "thinking":
                raise ConversionError(
                    f"{field} 含有 thinking 區塊，OpenAI 相容上游不支援此功能。",
                    "請改用 anthropic 相容的上游，或移除 thinking 設定。",
                )
            elif block_type in ("image", "document"):
                raise ConversionError(
                    f"{field} 含有 {block_type} 內容，本轉換器僅支援純文字。",
                    "改用 anthropic 相容上游即可保留多模態功能。",
                )
            else:
                raise ConversionError(f"{field} 含有不支援的內容類型：{block_type}")
        # 以換行分隔各文字區塊：直接串接會讓相鄰字詞黏在一起（例如「第一段第二段」）。
        return "\n".join(texts)
    raise ConversionError(f"{field} 的格式無法解析。")


def anthropic_request_to_openai(payload: Dict[str, Any]) -> Dict[str, Any]:
    """把 Anthropic Messages 請求轉成 OpenAI Chat Completions 請求。"""
    if not isinstance(payload, dict):
        raise ConversionError("請求主體不是合法的 JSON 物件。")
    if payload.get("tools"):
        raise ConversionError(
            "OpenAI 相容上游不支援 Anthropic 的 tool_use 工具呼叫。",
            "本轉換器僅支援 " + SUPPORTED_SCOPE,
        )

    messages: List[Dict[str, Any]] = []
    system = payload.get("system")
    if system:
        messages.append({"role": "system", "content": _text_from_blocks(system, "system")})
    for message in payload.get("messages") or []:
        role = message.get("role", "user")
        if role not in ("user", "assistant"):
            raise ConversionError(f"不支援的訊息角色：{role}")
        blocks = message.get("content")
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict) and block.get("type") in ("tool_use", "tool_result"):
                    raise ConversionError(
                        "OpenAI 相容上游不支援 tool_use / tool_result 區塊。",
                        "本轉換器僅支援 " + SUPPORTED_SCOPE,
                    )
        messages.append({"role": role, "content": _text_from_blocks(blocks, f"messages[{role}]")})

    result: Dict[str, Any] = {
        "model": payload.get("model", ""),
        "messages": messages,
        "stream": bool(payload.get("stream")),
    }
    if payload.get("max_tokens") is not None:
        result["max_tokens"] = payload["max_tokens"]
    if payload.get("temperature") is not None:
        result["temperature"] = payload["temperature"]
    if payload.get("top_p") is not None:
        result["top_p"] = payload["top_p"]
    if payload.get("stop_sequences"):
        result["stop"] = payload["stop_sequences"]
    return result


_FINISH_MAP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "content_filter": "refusal",
}


def openai_response_to_anthropic(data: Dict[str, Any], model: str = "") -> Dict[str, Any]:
    """把 OpenAI Chat Completions 回應轉成 Anthropic Message。"""
    choices = data.get("choices") or []
    if not choices:
        raise ConversionError("上游回應缺少 choices 欄位。")
    choice = choices[0]
    message = choice.get("message") or {}
    if message.get("tool_calls"):
        raise ConversionError(
            "上游回傳了工具呼叫，本轉換器不支援。",
            "本轉換器僅支援 " + SUPPORTED_SCOPE,
        )
    text = message.get("content") or ""
    finish = choice.get("finish_reason")
    usage = data.get("usage") or {}
    return {
        "id": data.get("id", ""),
        "type": "message",
        "role": "assistant",
        "model": data.get("model") or model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": _FINISH_MAP.get(finish or "", "end_turn"),
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
        },
    }


def _sse_event(name: str, data: Dict[str, Any]) -> bytes:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {name}\ndata: {payload}\n\n".encode("utf-8")


def openai_stream_to_anthropic(chunks: Iterator[bytes], model: str = "") -> Iterator[bytes]:
    """把 OpenAI 的串流事件轉成 Anthropic 的 SSE 事件序列。"""
    started = False
    text_buffer: List[str] = []
    stop_reason = "end_turn"
    usage_out = 0

    for raw in chunks:
        for line in raw.split(b"\n"):
            text = line.decode("utf-8", errors="replace").strip()
            if not text or not text.startswith("data:"):
                continue
            payload = text[5:].strip()
            if payload == "[DONE]":
                continue
            try:
                event = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if event.get("usage"):
                usage_out = event["usage"].get("completion_tokens", usage_out)
            for choice in event.get("choices") or []:
                delta = choice.get("delta") or {}
                piece = delta.get("content")
                if piece:
                    if not started:
                        started = True
                        yield _sse_event("message_start", {
                            "type": "message_start",
                            "message": {
                                "id": event.get("id", ""),
                                "type": "message",
                                "role": "assistant",
                                "model": model,
                                "content": [],
                                "stop_reason": None,
                                "stop_sequence": None,
                                "usage": {"input_tokens": 0, "output_tokens": 0},
                            },
                        })
                        yield _sse_event("content_block_start", {
                            "type": "content_block_start",
                            "index": 0,
                            "content_block": {"type": "text", "text": ""},
                        })
                    yield _sse_event("content_block_delta", {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": piece},
                    })
                    text_buffer.append(piece)
                if choice.get("finish_reason"):
                    stop_reason = _FINISH_MAP.get(choice["finish_reason"], "end_turn")

    if not started:
        yield _sse_event("message_start", {
            "type": "message_start",
            "message": {
                "id": "", "type": "message", "role": "assistant", "model": model,
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        })
        yield _sse_event("content_block_start", {
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "text", "text": ""},
        })
    yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0})
    yield _sse_event("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
        "usage": {"output_tokens": usage_out},
    })
    yield _sse_event("message_stop", {"type": "message_stop"})


def describe_scope() -> Dict[str, Any]:
    """回傳本轉換器的支援範圍說明（顯示於 UI）。"""
    return {
        "supported": SUPPORTED_SCOPE,
        "streaming": True,
        "unsupported": ["影像 / 檔案內容", "工具呼叫 tool_use / tool_result", "thinking 區塊"],
    }
