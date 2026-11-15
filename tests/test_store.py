"""設定儲存層測試：CRUD、原子寫入、正規化。"""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

from cog.models import (
    API_FORMAT_ANTHROPIC,
    API_FORMAT_OPENAI,
    AppSettings,
    EndpointProfile,
)
from cog.paths import atomic_write_json, read_json
from cog.store import ProfileStore, SettingsStore

from tests.helpers import TempHomeTestCase


class TestProfileStore(TempHomeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = ProfileStore()

    def test_empty_store_returns_empty_list(self) -> None:
        self.assertEqual([], self.store.list())

    def test_save_and_load_roundtrip(self) -> None:
        profile = EndpointProfile(name="MiniMax", provider="minimax",
                                  base_url="https://api.minimax.test/anthropic",
                                  model_id="MiniMax-M2.7")
        self.store.save(profile)
        loaded = self.store.get(profile.id)
        self.assertIsNotNone(loaded)
        self.assertEqual("MiniMax", loaded.name)
        self.assertEqual("MiniMax-M2.7", loaded.model_id)

    def test_save_with_same_id_updates_in_place(self) -> None:
        profile = EndpointProfile(name="舊名稱")
        self.store.save(profile)
        profile.name = "新名稱"
        self.store.save(profile)
        self.assertEqual(1, len(self.store.list()))
        self.assertEqual("新名稱", self.store.get(profile.id).name)

    def test_delete_removes_profile(self) -> None:
        profile = EndpointProfile(name="要刪的")
        self.store.save(profile)
        self.assertTrue(self.store.delete(profile.id))
        self.assertEqual([], self.store.list())
        self.assertFalse(self.store.delete(profile.id))

    def test_corrupted_file_does_not_crash(self) -> None:
        """設定檔損毀時 App 仍要能開起來。"""
        self.store.path.parent.mkdir(parents=True, exist_ok=True)
        self.store.path.write_text("{ this is not json", encoding="utf-8")
        self.assertEqual([], self.store.list())

    def test_invalid_entry_is_skipped(self) -> None:
        self.store.path.parent.mkdir(parents=True, exist_ok=True)
        self.store.path.write_text(json.dumps({
            "version": 1,
            "profiles": [{"id": "ok", "name": "好的", "timeout": 30},
                         "not-a-dict",
                         {"id": "bad", "name": "壞的", "api_format": "不存在的格式"}],
        }), encoding="utf-8")
        names = [p.name for p in self.store.list()]
        self.assertIn("好的", names)
        self.assertNotIn("壞的", names)


class TestSettingsStore(TempHomeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = SettingsStore()

    def test_defaults_when_missing(self) -> None:
        settings = self.store.load()
        self.assertEqual(8443, settings.port)
        self.assertTrue(settings.use_tls)
        self.assertEqual("lan", settings.bind_mode)

    def test_save_and_load(self) -> None:
        settings = self.store.load()
        settings.port = 9443
        settings.ip_allowlist = ["192.168.0.54"]
        self.store.save(settings)
        loaded = self.store.load()
        self.assertEqual(9443, loaded.port)
        self.assertEqual(["192.168.0.54"], loaded.ip_allowlist)

    def test_corrupted_settings_fall_back_to_defaults(self) -> None:
        self.store.path.parent.mkdir(parents=True, exist_ok=True)
        self.store.path.write_text("<<<broken", encoding="utf-8")
        self.assertEqual(8443, self.store.load().port)


class TestAtomicWrite(TempHomeTestCase):
    def test_write_is_valid_json(self) -> None:
        target = Path(self._tmp) / "nested" / "data.json"
        atomic_write_json(target, {"a": 1, "文字": "值"})
        self.assertEqual({"a": 1, "文字": "值"}, read_json(target))

    def test_no_temp_files_left_behind(self) -> None:
        target = Path(self._tmp) / "data.json"
        atomic_write_json(target, {"a": 1})
        leftovers = [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual([], leftovers)


class TestModelNormalization(unittest.TestCase):
    def test_invalid_bind_mode_falls_back_to_lan(self) -> None:
        settings = AppSettings.from_dict({"bind_mode": "外太空"})
        self.assertEqual("lan", settings.bind_mode)

    def test_port_is_clamped(self) -> None:
        self.assertEqual(65535, AppSettings.from_dict({"port": 99999}).port)
        self.assertEqual(1, AppSettings.from_dict({"port": 0}).port)
        self.assertEqual(8443, AppSettings.from_dict({"port": "不是數字"}).port)

    def test_unknown_keys_are_ignored(self) -> None:
        settings = AppSettings.from_dict({"port": 9000, "完全陌生的鍵": "x"})
        self.assertEqual(9000, settings.port)

    def test_profile_rejects_unknown_api_format(self) -> None:
        with self.assertRaises(ValueError):
            EndpointProfile(name="x", api_format="grpc")

    def test_profile_key_account_is_derived_from_id(self) -> None:
        profile = EndpointProfile(name="x")
        self.assertEqual(f"profile:{profile.id}", profile.key_account)

    def test_profile_rejects_non_positive_timeout(self) -> None:
        with self.assertRaises(ValueError):
            EndpointProfile(name="x", timeout=0)

    def test_serialization_never_contains_key_material(self) -> None:
        profile = EndpointProfile(name="x", base_url="https://a.test")
        payload = profile.to_dict()
        self.assertNotIn("api_key", payload)
        self.assertNotIn("key", payload)
        self.assertIn("key_account", payload)


if __name__ == "__main__":
    unittest.main()
