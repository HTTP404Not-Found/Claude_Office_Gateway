"""跨機器搬移測試：設定匯出不含機密、機器辨識、憑證覆蓋與重生。"""
from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path

from cog.certs import certificate_info, generate_self_signed
from cog.models import EndpointProfile
from cog.paths import certs_dir
from cog.portability import (
    certificate_covers,
    cert_covered_ips,
    current_machine_profile,
    detect_foreign_source,
    ensure_certificate,
    ensure_install_record,
    export_settings,
    import_settings,
    machine_fingerprint,
    plan_migration,
    read_install_record,
)
from cog.service import GatewayService
from cog.store import ProfileStore

from tests.helpers import TempHomeTestCase

SECRET_MARKER = "sk-DO-NOT-LEAK-1234567890"


class TestExportImport(TempHomeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.service = GatewayService()
        self.profile = EndpointProfile(name="MiniMax", provider="minimax",
                                       base_url="https://api.minimax.test/anthropic",
                                       model_id="MiniMax-M2.7",
                                       notes="含機密的筆記")
        self.service.profile_store.save(self.profile)
        self.service.settings.port = 9443
        self.service.settings.ip_allowlist = ["192.168.0.54"]
        self.service.save_settings(self.service.settings)

    def _export(self) -> Path:
        target = Path(self._tmp) / "export.json"
        export_settings(target, {"profiles": [p.to_dict() for p in self.service.profiles()]},
                        self.service.settings.to_dict())
        return target

    def test_export_contains_no_api_key(self) -> None:
        raw = self._export().read_text(encoding="utf-8")
        self.assertNotIn(SECRET_MARKER, raw)
        self.assertNotIn("api_key", raw)
        self.assertNotIn("x-api-key", raw)

    def test_export_contains_no_token(self) -> None:
        raw = self._export().read_text(encoding="utf-8")
        payload = json.loads(raw)
        self.assertNotIn("token", payload)
        self.assertNotIn("gateway-token", raw)

    def test_export_has_expected_format(self) -> None:
        payload = json.loads(self._export().read_text(encoding="utf-8"))
        self.assertEqual("claude-office-gateway-settings", payload["format"])
        self.assertEqual(machine_fingerprint(), payload["source_machine"])
        self.assertIn("profiles", payload)
        self.assertIn("settings", payload)

    def test_import_roundtrip(self) -> None:
        target = self._export()
        payload = import_settings(target)
        self.assertEqual(1, len(payload["profiles"]["profiles"]))
        self.assertEqual(9443, payload["settings"]["port"])
        self.assertEqual(["192.168.0.54"], payload["settings"]["ip_allowlist"])

    def test_import_rejects_foreign_file(self) -> None:
        bogus = Path(self._tmp) / "bogus.json"
        bogus.write_text(json.dumps({"format": "something-else"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            import_settings(bogus)

    def test_import_rejects_broken_json(self) -> None:
        bogus = Path(self._tmp) / "broken.json"
        bogus.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            import_settings(bogus)


class TestMachineDetection(TempHomeTestCase):
    def test_same_machine_is_not_foreign(self) -> None:
        foreign, source = detect_foreign_source({"source_machine": machine_fingerprint()})
        self.assertFalse(foreign)
        self.assertEqual(machine_fingerprint(), source)

    def test_other_machine_is_detected(self) -> None:
        foreign, source = detect_foreign_source({"source_machine": "someone-elses-mac-arm64"})
        self.assertTrue(foreign)
        self.assertEqual("someone-elses-mac-arm64", source)

    def test_missing_source_is_not_foreign(self) -> None:
        foreign, source = detect_foreign_source({})
        self.assertFalse(foreign)
        self.assertEqual("", source)

    def test_machine_profile_is_stable(self) -> None:
        first = current_machine_profile()
        second = current_machine_profile()
        self.assertEqual(first["fingerprint"], second["fingerprint"])

    def test_plan_migration_counts_profiles(self) -> None:
        plan = plan_migration({
            "source_machine": machine_fingerprint(),
            "profiles": {"profiles": [
                {"id": "a", "name": "A"},
                {"id": "b", "name": "B"},
            ]},
        }, current_profile_ids=["a"])
        self.assertEqual(2, plan["profile_count"])
        self.assertEqual(["B"], plan["new_profiles"])
        self.assertEqual(["A"], plan["overwrite_profiles"])
        self.assertTrue(plan["needs_api_key"])


class TestInstallRecord(TempHomeTestCase):
    def test_record_is_created_on_first_run(self) -> None:
        record = ensure_install_record()
        self.assertIn("first_seen", record)
        self.assertEqual(machine_fingerprint(), record["fingerprint"])

    def test_record_persists_across_calls(self) -> None:
        first = ensure_install_record()
        second = ensure_install_record()
        self.assertEqual(first["first_seen"], second["first_seen"])

    def test_record_is_written_to_disk(self) -> None:
        ensure_install_record()
        self.assertTrue(read_install_record())


class TestCertificateCoverage(TempHomeTestCase):
    def test_generated_certificate_contains_requested_ips(self) -> None:
        directory = Path(self._tmp) / "certs"
        info = generate_self_signed(ips=["192.168.0.54", "10.0.0.1"],
                                    dns_names=["localhost"], directory=directory)
        ips = cert_covered_ips(info.cert_path)
        self.assertIn("192.168.0.54", ips)
        self.assertIn("10.0.0.1", ips)

    def test_coverage_detects_missing_ip(self) -> None:
        directory = Path(self._tmp) / "certs"
        info = generate_self_signed(ips=["192.168.0.54"], dns_names=["localhost"],
                                    directory=directory)
        ok, message = certificate_covers(info.cert_path, ["192.168.0.55"], ["localhost"])
        self.assertFalse(ok)
        self.assertIn("192.168.0.55", message)

    def test_coverage_accepts_matching_ip(self) -> None:
        directory = Path(self._tmp) / "certs"
        info = generate_self_signed(ips=["192.168.0.54"], dns_names=["localhost"],
                                    directory=directory)
        ok, _ = certificate_covers(info.cert_path, ["192.168.0.54"], ["localhost"])
        self.assertTrue(ok)

    def test_ensure_certificate_regenerates_when_missing(self) -> None:
        info, regenerated = ensure_certificate()
        self.assertTrue(regenerated)
        self.assertTrue(os.path.exists(info.cert_path))

    def test_ensure_certificate_is_idempotent(self) -> None:
        ensure_certificate()
        _, regenerated = ensure_certificate()
        self.assertFalse(regenerated)

    def test_forced_regeneration_creates_new_certificate(self) -> None:
        first, _ = ensure_certificate()
        second, regenerated = ensure_certificate(regenerate=True)
        self.assertTrue(regenerated)
        self.assertNotEqual(first.fingerprint_sha256, second.fingerprint_sha256)

    def test_certificate_is_stored_in_app_support(self) -> None:
        ensure_certificate()
        self.assertTrue((certs_dir() / "gateway-cert.pem").exists())


class TestMigrationApply(TempHomeTestCase):
    """模擬「把舊 Mac 的設定搬到新 Mac」的完整流程。"""

    def setUp(self) -> None:
        super().setUp()
        self.service = GatewayService()
        self.source = Path(self._tmp) / "from-old-mac.json"
        export_settings(
            self.source,
            {"profiles": [{
                "id": "abc123", "name": "MiniMax", "provider": "minimax",
                "base_url": "https://api.minimax.test/anthropic",
                "model_id": "MiniMax-M2.7", "timeout": 90.0,
                "key_account": "profile:abc123", "api_format": "anthropic",
                "extra_headers": {}, "notes": "", "created_at": "",
            }]},
            {"port": 9443, "use_tls": True, "bind_mode": "lan",
             "allowed_origins": ["https://pivot.claude.ai"],
             "ip_allowlist": ["192.168.0.54"], "upstream_mode": "direct",
             "local_proxy_base_url": "", "request_timeout": 45.0,
             "verify_upstream_tls": True, "max_log_entries": 200,
             "model_aliases": {"claude-sonnet-4-6": "MiniMax-M2.7"},
             "trust_scope": "system", "active_profile_id": "abc123",
             "log_request_bodies": False},
        )

    def test_plan_reports_foreign_machine(self) -> None:
        plan = self.service.plan_migration(str(self.source))
        self.assertEqual(1, plan["profile_count"])
        self.assertEqual(1, len(plan["new_profiles"]))

    def test_apply_imports_profiles_and_settings(self) -> None:
        report = self.service.apply_migration(str(self.source))
        self.assertEqual(1, report["imported_profiles"])
        profiles = self.service.profiles()
        self.assertEqual(1, len(profiles))
        self.assertEqual("MiniMax", profiles[0].display_name)
        self.assertEqual(9443, self.service.settings.port)
        self.assertEqual(["192.168.0.54"], self.service.settings.ip_allowlist)
        self.assertEqual(45.0, self.service.settings.request_timeout)

    def test_apply_preserves_model_aliases(self) -> None:
        self.service.apply_migration(str(self.source))
        self.assertEqual({"claude-sonnet-4-6": "MiniMax-M2.7"},
                         self.service.settings.model_aliases)

    def test_apply_regenerates_certificate_for_new_machine(self) -> None:
        """舊憑證的 SAN 綁舊機 IP，新機一定要重簽。"""
        report = self.service.apply_migration(str(self.source))
        self.assertTrue(report["certificate_regenerated"])
        self.assertTrue((certs_dir() / "gateway-cert.pem").exists())

    def test_apply_lists_profiles_needing_api_key(self) -> None:
        report = self.service.apply_migration(str(self.source))
        self.assertIn("MiniMax", report["needs_key_profiles"])

    def test_applied_profile_still_has_no_stored_key(self) -> None:
        """搬進來的設定只帶 key_account，Keychain 裡仍是空的。"""
        self.service.apply_migration(str(self.source))
        profile = self.service.profiles()[0]
        self.assertEqual("profile:abc123", profile.key_account)
        self.assertEqual("", self.service.api_key_for(profile))

    def test_migration_is_idempotent(self) -> None:
        self.service.apply_migration(str(self.source))
        self.service.apply_migration(str(self.source))
        self.assertEqual(1, len(self.service.profiles()))


if __name__ == "__main__":
    unittest.main()
