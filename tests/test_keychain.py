"""Keychain 測試。

使用獨立於正式資料的測試服務名稱，測完必定清除，不會碰到使用者的金鑰。
"""
from __future__ import annotations

import unittest

from cog.keychain import delete_secret, get_secret, has_secret, set_secret

TEST_SERVICE = "com.claudeofficegateway.test"
ACCOUNT = "profile:test-account"


class TestKeychain(unittest.TestCase):
    def setUp(self) -> None:
        delete_secret(ACCOUNT, TEST_SERVICE)

    def tearDown(self) -> None:
        delete_secret(ACCOUNT, TEST_SERVICE)

    def test_missing_item_returns_none(self) -> None:
        self.assertIsNone(get_secret(ACCOUNT, TEST_SERVICE))

    def test_set_then_get(self) -> None:
        set_secret(ACCOUNT, "秘密值-123", TEST_SERVICE)
        self.assertEqual("秘密值-123", get_secret(ACCOUNT, TEST_SERVICE))
        self.assertTrue(has_secret(ACCOUNT, TEST_SERVICE))

    def test_overwrite_existing_item(self) -> None:
        set_secret(ACCOUNT, "第一個", TEST_SERVICE)
        set_secret(ACCOUNT, "第二個", TEST_SERVICE)
        self.assertEqual("第二個", get_secret(ACCOUNT, TEST_SERVICE))

    def test_delete_removes_item(self) -> None:
        set_secret(ACCOUNT, "待刪除", TEST_SERVICE)
        self.assertTrue(delete_secret(ACCOUNT, TEST_SERVICE))
        self.assertIsNone(get_secret(ACCOUNT, TEST_SERVICE))

    def test_delete_missing_item_returns_false(self) -> None:
        self.assertFalse(delete_secret(ACCOUNT, TEST_SERVICE))

    def test_accounts_are_isolated(self) -> None:
        other = "profile:other-account"
        delete_secret(other, TEST_SERVICE)
        try:
            set_secret(ACCOUNT, "A", TEST_SERVICE)
            set_secret(other, "B", TEST_SERVICE)
            self.assertEqual("A", get_secret(ACCOUNT, TEST_SERVICE))
            self.assertEqual("B", get_secret(other, TEST_SERVICE))
        finally:
            delete_secret(other, TEST_SERVICE)

    def test_unicode_secret_roundtrip(self) -> None:
        """金鑰常含中文與符號，不能在寫入時被截斷或轉碼。"""
        secret = "sk-測試-🔑-1234"
        set_secret(ACCOUNT, secret, TEST_SERVICE)
        self.assertEqual(secret, get_secret(ACCOUNT, TEST_SERVICE))


if __name__ == "__main__":
    unittest.main()
