"""日誌與遮罩測試：任何金鑰都不該出現在日誌或匯出檔中。"""
from __future__ import annotations

import json
import unittest

from cog.diagnostics import LogEntry, LogStore, mask_secret, redact_headers, redact_text

SECRET = "sk-ant-api03-SUPERSECRET-9999"


class TestRedaction(unittest.TestCase):
    def test_bearer_token_is_masked(self) -> None:
        text = redact_text(f"Authorization: Bearer {SECRET}")
        self.assertNotIn(SECRET, text)
        self.assertIn("Bearer", text)

    def test_x_api_key_is_masked(self) -> None:
        text = redact_text(f"x-api-key: {SECRET}")
        self.assertNotIn(SECRET, text)

    def test_raw_api_key_in_text_is_masked(self) -> None:
        text = redact_text(f"錯誤訊息中出現了 {SECRET} 這樣的內容")
        self.assertNotIn(SECRET, text)

    def test_mask_keeps_short_prefix(self) -> None:
        masked = mask_secret(SECRET)
        self.assertTrue(masked.endswith("9999"))
        self.assertNotIn("SUPERSECRET", masked)

    def test_headers_are_redacted(self) -> None:
        headers = redact_headers({
            "Authorization": f"Bearer {SECRET}",
            "x-api-key": SECRET,
            "Content-Type": "application/json",
        })
        blob = json.dumps(headers)
        self.assertNotIn(SECRET, blob)
        self.assertEqual("application/json", headers["Content-Type"])

    def test_short_values_are_fully_masked(self) -> None:
        """太短的值沒有可保留的前綴，就整個遮掉，不能洩漏原文。"""
        masked = mask_secret("abc")
        self.assertNotIn("abc", masked)
        self.assertTrue(masked)


class TestLogStore(unittest.TestCase):
    def test_entries_are_capped(self) -> None:
        """「最多保留筆數」必須真的生效，否則日誌會無限成長。"""
        store = LogStore(max_entries=50)
        for index in range(200):
            store.add(LogEntry(method="GET", path=f"/p{index}", status=200))
        self.assertEqual(50, len(store))

    def test_lowering_limit_trims_existing_entries(self) -> None:
        store = LogStore(max_entries=200)
        for index in range(150):
            store.add(LogEntry(method="GET", path=f"/p{index}", status=200))
        store.set_max(50)
        self.assertEqual(50, len(store))

    def test_newest_entries_are_kept(self) -> None:
        store = LogStore(max_entries=50)
        for index in range(120):
            store.add(LogEntry(method="GET", path=f"/p{index}", status=200))
        paths = [entry.path for entry in store.all()]
        self.assertIn("/p119", paths)
        self.assertNotIn("/p0", paths)

    def test_clear_empties_store(self) -> None:
        store = LogStore()
        store.add(LogEntry(method="GET", path="/x", status=200))
        store.clear()
        self.assertEqual(0, len(store))

    def test_export_does_not_leak_secrets(self) -> None:
        store = LogStore()
        store.add(LogEntry(method="POST", path="/v1/messages", status=401,
                           error=f"token 無效：{SECRET}"))
        store.add(LogEntry(method="POST", path="/v1/messages", status=200,
                           note=f"使用金鑰 {SECRET} 成功"))
        blob = store.export_json()
        self.assertNotIn(SECRET, blob)
        text = store.export_text()
        self.assertNotIn(SECRET, text)

    def test_export_json_is_parseable(self) -> None:
        store = LogStore()
        store.add(LogEntry(method="GET", path="/health", status=200))
        data = json.loads(store.export_json())
        self.assertIn("entries", data)


if __name__ == "__main__":
    unittest.main()
