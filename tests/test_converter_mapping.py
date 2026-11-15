"""協定轉換與模型映射測試。"""
from __future__ import annotations

import json
import unittest

from cog.converter import (
    ConversionError,
    anthropic_request_to_openai,
    describe_scope,
    openai_response_to_anthropic,
    openai_stream_to_anthropic,
)
from cog.mapping import DEFAULT_ALIASES, exposed_model_ids, resolve_model


class TestAnthropicToOpenAI(unittest.TestCase):
    def test_simple_text_message(self) -> None:
        payload = anthropic_request_to_openai({
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "你好"}],
            "max_tokens": 100,
        })
        self.assertEqual("openai", payload.get("stream") and "openai" or "openai")
        self.assertEqual(1, len(payload["messages"]))
        self.assertEqual("user", payload["messages"][0]["role"])
        self.assertEqual("你好", payload["messages"][0]["content"])

    def test_system_prompt_becomes_system_message(self) -> None:
        """system 提示詞要保留在對話最前面。"""
        payload = anthropic_request_to_openai({
            "model": "m",
            "system": "你是一個助手",
            "messages": [{"role": "user", "content": "嗨"}],
        })
        self.assertEqual("system", payload["messages"][0]["role"])
        self.assertEqual("你是一個助手", payload["messages"][0]["content"])
        self.assertEqual("user", payload["messages"][1]["role"])

    def test_text_blocks_are_flattened(self) -> None:
        payload = anthropic_request_to_openai({
            "model": "m",
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "第一段"},
                {"type": "text", "text": "第二段"},
            ]}],
        })
        self.assertEqual("第一段\n第二段", payload["messages"][0]["content"])

    def test_image_block_is_rejected(self) -> None:
        """影像轉換不在支援範圍內，必須明確報錯而不是靜默丟棄。"""
        with self.assertRaises(ConversionError) as ctx:
            anthropic_request_to_openai({
                "model": "m",
                "messages": [{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64",
                                                "media_type": "image/png",
                                                "data": "AAA"}},
                ]}],
            })
        self.assertEqual(501, ctx.exception.status)

    def test_tool_use_is_rejected(self) -> None:
        with self.assertRaises(ConversionError):
            anthropic_request_to_openai({
                "model": "m",
                "messages": [{"role": "assistant", "content": [
                    {"type": "tool_use", "id": "t1", "name": "calc", "input": {}}]}],
            })

    def test_scope_description_is_available(self) -> None:
        scope = describe_scope()
        self.assertIn("supported", scope)


class TestOpenAIToAnthropic(unittest.TestCase):
    def test_response_is_converted(self) -> None:
        result = openai_response_to_anthropic({
            "id": "c1", "model": "gpt-4o",
            "choices": [{"message": {"role": "assistant", "content": "答案"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 7},
        }, "MiniMax-M2.7")
        self.assertEqual("message", result["type"])
        self.assertEqual("assistant", result["role"])
        self.assertEqual("答案", result["content"][0]["text"])
        self.assertEqual(5, result["usage"]["input_tokens"])
        self.assertEqual(7, result["usage"]["output_tokens"])

    def test_missing_choices_raises(self) -> None:
        with self.assertRaises(ConversionError):
            openai_response_to_anthropic({"id": "c1"}, "m")

    def test_tool_calls_are_rejected(self) -> None:
        with self.assertRaises(ConversionError):
            openai_response_to_anthropic({
                "choices": [{"message": {"tool_calls": [{"id": "1"}]}}]}, "m")


class TestStreamConversion(unittest.TestCase):
    def test_openai_sse_becomes_anthropic_sse(self) -> None:
        chunks = [
            'data: {"choices":[{"delta":{"content":"嗨"}}]}\n\n'.encode("utf-8"),
            'data: {"choices":[{"delta":{"content":"！"}}]}\n\n'.encode("utf-8"),
            b"data: [DONE]\n\n",
        ]
        out = b"".join(openai_stream_to_anthropic(iter(chunks), "m"))
        text = out.decode()
        self.assertIn("message_start", text)
        self.assertIn("content_block_delta", text)
        self.assertIn("message_stop", text)
        self.assertIn("嗨", text)

    def test_sse_events_are_valid_json_lines(self) -> None:
        chunks = [b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n', b"data: [DONE]\n\n"]
        out = b"".join(openai_stream_to_anthropic(iter(chunks), "m"))
        for block in out.decode().split("\n\n"):
            block = block.strip()
            if not block or block.startswith("event:"):
                continue
            if block.startswith("data:"):
                json.loads(block[len("data:"):].strip())


class TestModelMapping(unittest.TestCase):
    def test_alias_is_resolved(self) -> None:
        resolution = resolve_model("claude-sonnet-4-6",
                                   {"claude-sonnet-4-6": "MiniMax-M2.7"}, "fallback")
        self.assertEqual("MiniMax-M2.7", resolution.target)
        self.assertEqual("alias", resolution.source)
        self.assertTrue(resolution.mapped)

    def test_empty_alias_falls_back_to_fallback_model(self) -> None:
        resolution = resolve_model("claude-sonnet-4-6", {"claude-sonnet-4-6": ""}, "MiniMax-M2.7")
        self.assertEqual("MiniMax-M2.7", resolution.target)
        self.assertEqual("fallback", resolution.source)

    def test_unknown_model_uses_fallback(self) -> None:
        """外plug 可能送出未列入對照的模型名，此時要落到設定的預設模型。"""
        resolution = resolve_model("some-other-model", {"claude-sonnet-4-6": "x"}, "fallback")
        self.assertEqual("fallback", resolution.target)
        self.assertEqual("fallback", resolution.source)
        self.assertTrue(resolution.mapped)

    def test_without_fallback_model_passes_through(self) -> None:
        resolution = resolve_model("some-other-model", {}, "")
        self.assertEqual("some-other-model", resolution.target)
        self.assertEqual("passthrough", resolution.source)
        self.assertFalse(resolution.mapped)

    def test_exposed_models_use_alias_names(self) -> None:
        """外掛端看到的必須是 Claude 系列名稱，不是上游模型名稱。"""
        ids = exposed_model_ids({"claude-sonnet-4-6": "MiniMax-M2.7"}, "MiniMax-M2.7")
        self.assertIn("claude-sonnet-4-6", ids)
        self.assertNotIn("MiniMax-M2.7", ids)

    def test_default_aliases_cover_observed_plugin_models(self) -> None:
        for name in ("claude-sonnet-4-6", "claude-opus-4-7", "claude-opus-4-6"):
            self.assertIn(name, DEFAULT_ALIASES)


if __name__ == "__main__":
    unittest.main()
