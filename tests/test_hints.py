"""上游錯誤提示的測試。

重點是 402（帳戶餘額不足）：上游的訊息已經寫得很清楚，
App 卻只會說「請確認 Base URL 與 API Key」，等於把使用者帶錯方向。
"""
from __future__ import annotations

import unittest

from cog.hints import (body_mentions, short_status_hint, upstream_error_detail,
                         upstream_status_hint)
from cog.tester import _status_hint

BALANCE_BODY = ('{"type":"error","error":{"type":"insufficient_balance_error",'
                '"message":"insufficient balance (1008)"},'
                '"request_id":"074788cbffd3d06c43ccca541527e83a"}')


class TestStatusHints(unittest.TestCase):
    def test_402_says_balance_not_base_url(self) -> None:
        hint = upstream_status_hint(402, BALANCE_BODY)
        self.assertIn("餘額不足", hint)
        self.assertIn("儲值", hint)
        self.assertNotIn("Base URL", hint)

    def test_402_short_hint_for_office_plugin(self) -> None:
        self.assertIn("餘額不足", short_status_hint(402, BALANCE_BODY))

    def test_401_points_to_key(self) -> None:
        hint = upstream_status_hint(401, "")
        self.assertIn("金鑰", hint)
        self.assertIn("API Key", hint)

    def test_404_model_not_found(self) -> None:
        hint = upstream_status_hint(404, '{"error":{"message":"model: X does not exist"}}')
        self.assertIn("模型不存在", hint)
        self.assertNotIn("Base URL 請填", hint)

    def test_404_path_not_found(self) -> None:
        hint = upstream_status_hint(404, '{"error":{"message":"not found"}}')
        self.assertIn("路徑不存在", hint)

    def test_429_rate_limit(self) -> None:
        hint = upstream_status_hint(429, '{"error":{"message":"rate limit exceeded"}}')
        self.assertIn("速率限制", hint)

    def test_5xx_upstream_error(self) -> None:
        self.assertIn("上游伺服器錯誤", upstream_status_hint(503, ""))

    def test_region_hint_can_be_disabled(self) -> None:
        self.assertNotIn("minimaxi.com", upstream_status_hint(401, "", region_hint=False))

    def test_tester_uses_shared_hints(self) -> None:
        """tester.py 與 hints.py 必須是同一份判斷，否則兩處說法會不一致。"""
        self.assertEqual(upstream_status_hint(402, BALANCE_BODY), _status_hint(402, BALANCE_BODY))


class TestUpstreamErrorDetail(unittest.TestCase):
    """上游的真正原因一定要能被抽出來（外plug只看得到一句話的摘要）。"""

    def test_extracts_message_from_error_object(self) -> None:
        body = ('{"type":"error","error":{"type":"invalid_request_error",'
                '"message":"invalid params, tool call result does not follow tool call (2013)"}}')
        detail = upstream_error_detail(body)
        self.assertIn("tool call result does not follow tool call", detail)

    def test_extracts_message_from_flat_body(self) -> None:
        self.assertIn("unknown model", upstream_error_detail('{"message":"unknown model \'x\'"}'))

    def test_plain_text_body_is_kept(self) -> None:
        self.assertIn("insufficient balance", upstream_error_detail("insufficient balance (1008)"))

    def test_empty_body_gives_nothing(self) -> None:
        self.assertEqual("", upstream_error_detail(""))

    def test_short_hint_carries_upstream_reason(self) -> None:
        body = ('{"error":{"message":"invalid params, function parameters is empty (2013)"}}')
        hint = short_status_hint(400, body)
        self.assertIn("function parameters is empty", hint)

    def test_short_hint_does_not_repeat_what_it_already_says(self) -> None:
        """402 的摘要本來就寫了餘額不足，不必再把同一句原文貼一次。"""
        hint = short_status_hint(402, BALANCE_BODY)
        self.assertIn("餘額不足", hint)
        self.assertEqual(1, hint.count("insufficient balance"))


class TestBodyMentions(unittest.TestCase):
    def test_case_insensitive(self) -> None:
        self.assertTrue(body_mentions("INSUFFICIENT BALANCE", "insufficient balance"))

    def test_no_match(self) -> None:
        self.assertFalse(body_mentions("hello", "balance"))

    def test_empty_body(self) -> None:
        self.assertFalse(body_mentions("", "balance"))


if __name__ == "__main__":
    unittest.main()


class TestContentExtraction(unittest.TestCase):
    """自我檢測對空內容的判讀。"""

    def test_text_blocks_are_extracted(self) -> None:
        from cog.tester import extract_text
        text, kinds = extract_text([{"type": "text", "text": "你好"}])
        self.assertEqual("你好", text)
        self.assertEqual(["text"], kinds)

    def test_thinking_only_reports_kinds(self) -> None:
        from cog.tester import extract_text
        text, kinds = extract_text([{"type": "thinking", "thinking": "推理中"}])
        self.assertEqual("", text)
        self.assertEqual(["thinking"], kinds)

    def test_multiple_blocks_are_separated(self) -> None:
        from cog.tester import extract_text
        text, _ = extract_text([{"type": "text", "text": "A"}, {"type": "text", "text": "B"}])
        self.assertEqual("A\nB", text)

    def test_plain_string_content(self) -> None:
        from cog.tester import extract_text
        text, kinds = extract_text("純字串")
        self.assertEqual("純字串", text)
        self.assertEqual(["text"], kinds)

    def test_none_content(self) -> None:
        from cog.tester import extract_text
        self.assertEqual(("", []), extract_text(None))
