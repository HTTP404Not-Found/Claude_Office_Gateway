"""相容性修正的測試：只有上游明確抱怨時才動請求結構。

對應的實測（MiniMax api.minimax.cn/anthropic，2026-12-06）：
  * 工具沒有 input_schema → 400 function parameters is empty
  * tool_use 沒有後續 tool_result → 400 tool call result does not follow tool call
  * tool_result 找不到 tool_use → 400 tool result's tool id(...) not found
"""
from __future__ import annotations

import unittest

from cog.compat import (
    REPAIR_THINKING,
    REPAIR_TOOL_PAIRING,
    REPAIR_TOOL_SCHEMA,
    detect_repair_kind,
    repair_anthropic_payload,
)


class TestDetectRepairKind(unittest.TestCase):
    def test_detects_missing_input_schema(self) -> None:
        body = ('{"type":"error","error":{"type":"invalid_request_error",'
                '"message":"invalid params, function parameters is empty (2013)"}}')
        self.assertEqual(REPAIR_TOOL_SCHEMA, detect_repair_kind(body))

    def test_detects_tool_use_without_result(self) -> None:
        body = ('{"error":{"message":"invalid params, tool call result does not '
                'follow tool call (2013)"}}')
        self.assertEqual(REPAIR_TOOL_PAIRING, detect_repair_kind(body))

    def test_detects_tool_result_without_use(self) -> None:
        body = ("{'error':{'message':'invalid params, tool result's tool id(toolu_1) "
                "not found (2013)'}}")
        self.assertEqual(REPAIR_TOOL_PAIRING, detect_repair_kind(body))

    def test_detects_required_adaptive_thinking(self) -> None:
        body = ('{"error":{"message":"invalid params, model \"MiniMax-M4\" requires '
                'adaptive thinking; thinking.type=\"disabled\" (including '
                'reasoning.effort=none...)"}}')
        self.assertEqual(REPAIR_THINKING, detect_repair_kind(body))

    def test_other_errors_need_no_repair(self) -> None:
        self.assertEqual("", detect_repair_kind("""{"error":{"message":"unknown model 'x' (2013)"}}"""))
        self.assertEqual("", detect_repair_kind(""))
        self.assertEqual("", detect_repair_kind("insufficient balance (1008)"))


class TestThinkingRepair(unittest.TestCase):
    """MiniMax 強制 adaptive thinking，thinking.type="disabled" 會被整包拒絕。"""

    def test_disabled_thinking_is_removed(self) -> None:
        payload = {"model": "MiniMax-M4", "thinking": {"type": "disabled"},
                   "messages": [{"role": "user", "content": "hi"}]}
        repaired, notes = repair_anthropic_payload(payload, kinds=(REPAIR_THINKING,))
        self.assertNotIn("thinking", repaired)
        self.assertTrue(notes)

    def test_enabled_thinking_is_left_alone(self) -> None:
        payload = {"thinking": {"type": "enabled", "budget_tokens": 1024}}
        repaired, notes = repair_anthropic_payload(payload, kinds=(REPAIR_THINKING,))
        self.assertEqual([], notes)
        self.assertEqual({"type": "enabled", "budget_tokens": 1024}, repaired["thinking"])

    def test_thinking_repair_does_not_touch_messages(self) -> None:
        payload = {"thinking": {"type": "disabled"},
                   "messages": [{"role": "user", "content": "hi"}]}
        repaired, notes = repair_anthropic_payload(payload, kinds=(REPAIR_THINKING,))
        self.assertEqual([{"role": "user", "content": "hi"}], repaired["messages"])

    def test_original_payload_is_not_modified_in_place(self) -> None:
        payload = {"thinking": {"type": "disabled"}}
        repair_anthropic_payload(payload, kinds=(REPAIR_THINKING,))
        self.assertEqual({"type": "disabled"}, payload["thinking"])


class TestRepairPayload(unittest.TestCase):
    def test_valid_payload_is_untouched(self) -> None:
        payload = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
        repaired, notes = repair_anthropic_payload(payload)
        self.assertEqual([], notes)
        self.assertEqual(payload, repaired)

    def test_tool_without_schema_gets_minimal_schema(self) -> None:
        payload = {"tools": [{"type": "text_editor_20250124", "name": "editor"}],
                   "messages": [{"role": "user", "content": "hi"}]}
        repaired, notes = repair_anthropic_payload(payload, kinds=(REPAIR_TOOL_SCHEMA,))
        self.assertTrue(notes)
        self.assertEqual({"type": "object", "properties": {}},
                         repaired["tools"][0]["input_schema"])

    def test_original_payload_is_not_modified_in_place(self) -> None:
        payload = {"tools": [{"type": "text_editor_20250124", "name": "editor"}]}
        repair_anthropic_payload(payload, kinds=(REPAIR_TOOL_SCHEMA,))
        self.assertNotIn("input_schema", payload["tools"][0])

    def test_schema_repair_leaves_messages_alone(self) -> None:
        payload = {"messages": [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "x"}]}]}
        repaired, notes = repair_anthropic_payload(payload, kinds=(REPAIR_TOOL_SCHEMA,))
        self.assertEqual([], notes)
        self.assertEqual("tool_result", repaired["messages"][0]["content"][0]["type"])

    def test_orphan_tool_use_becomes_text(self) -> None:
        payload = {"messages": [
            {"role": "user", "content": "ping"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "edit", "input": {}}]},
            {"role": "user", "content": "ok"}]}
        repaired, notes = repair_anthropic_payload(payload, kinds=(REPAIR_TOOL_PAIRING,))
        block = repaired["messages"][1]["content"][0]
        self.assertEqual("text", block["type"])
        self.assertIn("edit", block["text"])
        self.assertTrue(notes)

    def test_orphan_tool_result_becomes_text(self) -> None:
        payload = {"messages": [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "x"}]}]}
        repaired, notes = repair_anthropic_payload(payload, kinds=(REPAIR_TOOL_PAIRING,))
        block = repaired["messages"][0]["content"][0]
        self.assertEqual("text", block["type"])
        self.assertIn("t1", block["text"])

    def test_paired_tool_calls_are_kept_as_is(self) -> None:
        payload = {"messages": [
            {"role": "user", "content": "ping"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "edit", "input": {}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "done"}]}]}
        repaired, notes = repair_anthropic_payload(payload, kinds=(REPAIR_TOOL_PAIRING,))
        self.assertEqual([], notes)
        self.assertEqual("tool_use", repaired["messages"][1]["content"][0]["type"])
        self.assertEqual("tool_result", repaired["messages"][2]["content"][0]["type"])


if __name__ == "__main__":
    unittest.main()
