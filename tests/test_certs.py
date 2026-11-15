"""憑證信任安裝的測試。

重點：macOS 的資料目錄在 "Application Support" 底下，路徑含空格。
未加引號時 security 只會印出一整頁 usage 說明，安裝永遠失敗。
"""
from __future__ import annotations

import os
import shlex
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cog import certs as certs_module
from cog.certs import (
    SYSTEM_KEYCHAIN,
    CertificateError,
    _normalize_hash,
    _osascript_literal,
    _trust_failure,
    certificate_info,
    generate_self_signed,
    install_trust,
    remove_stale_trust,
    remove_trust,
)
from cog.models import TRUST_SYSTEM, TRUST_USER
from cog.portability import cert_covered_ips

from tests.helpers import TempHomeTestCase

class TestTrustCommandBuilding(unittest.TestCase):
    """安裝指令的組法。"""

    def setUp(self) -> None:
        # 真的建立一個「路徑含空格」的憑證檔，
        # 因為 install_trust() 會先檢查檔案是否存在。
        self._tmp = tempfile.mkdtemp(prefix="cog certs ")
        self.cert_path = os.path.join(self._tmp, "Application Support", "gateway-cert.pem")
        os.makedirs(os.path.dirname(self.cert_path), exist_ok=True)
        with open(self.cert_path, "w", encoding="utf-8") as handle:
            handle.write("-----BEGIN CERTIFICATE-----\n")
        self.addCleanup(shutil.rmtree, self._tmp, True)

    @property
    def space_path(self) -> str:
        return self.cert_path

    def test_system_command_quotes_paths_with_spaces(self) -> None:
        captured: dict = {}

        def fake_osascript(cmd: str):
            captured["cmd"] = cmd
            return True, ""

        with mock.patch("cog.certs._osascript", fake_osascript):
            ok, message = install_trust(self.space_path, TRUST_SYSTEM)
        self.assertTrue(ok, message)
        argv = shlex.split(captured["cmd"])
        self.assertEqual(
            ["/usr/bin/security", "add-trusted-cert", "-d", "-r", "trustRoot",
             "-k", SYSTEM_KEYCHAIN, self.space_path],
            argv,
            "路徑含空格時必須被當成單一參數，否則 security 會印 usage",
        )

    def test_system_command_has_no_bare_space_path(self) -> None:
        captured: dict = {}

        def fake_osascript(cmd: str):
            captured["cmd"] = cmd
            return True, ""

        with mock.patch("cog.certs._osascript", fake_osascript):
            install_trust(self.space_path, TRUST_SYSTEM)
        quoted = "'" + self.space_path + "'"
        self.assertIn(quoted, captured["cmd"], "含空格的憑證路徑必須整段加引號")

    def test_missing_cert_is_reported(self) -> None:
        ok, message = install_trust("/tmp/definitely-missing-cert.pem", TRUST_SYSTEM)
        self.assertFalse(ok)
        self.assertIn("憑證檔不存在", message)

    def test_failure_message_is_actionable(self) -> None:
        with mock.patch("cog.certs._osascript", lambda cmd: (False, "Usage: add-trusted-cert [-d] ...")):
            ok, message = install_trust(self.space_path, TRUST_SYSTEM)
        self.assertFalse(ok)
        self.assertNotIn("Usage: add-trusted-cert [-d]", message)
        self.assertIn("指令參數有誤", message)
        self.assertIn("使用者金鑰鏈", message)
        self.assertIn("sudo /usr/bin/security add-trusted-cert", message)
        self.assertIn("'" + self.space_path + "'", message)

    def test_remove_failure_is_actionable(self) -> None:
        with mock.patch("cog.certs._osascript", lambda cmd: (False, "SecCertificateAddToKeychain: Write permissions error.")):
            ok, message = remove_trust(self.space_path, TRUST_SYSTEM)
        self.assertFalse(ok)
        self.assertIn("沒有寫入金鑰鏈的權限", message)

    def test_user_scope_uses_argument_list(self) -> None:
        """使用者金鑰鏈走的是參數陣列，不需要 shell 引號。"""
        captured: dict = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            import subprocess
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch("cog.certs._run", fake_run):
            ok, message = install_trust(self.space_path, TRUST_USER)
        self.assertTrue(ok, message)
        self.assertIn(self.space_path, captured["cmd"])


class TestStaleCertificateCleanup(unittest.TestCase):
    """App 重新產生憑證後，舊的根憑證不能留在金鑰鏈裡。"""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="cog stale ")
        self.cert_path = os.path.join(self._tmp, "gateway-cert.pem")
        info = generate_self_signed(ips=["127.0.0.1"], dns_names=["localhost"],
                                   directory=Path(self._tmp))
        self.current = _normalize_hash(info.fingerprint_sha256)
        self.addCleanup(shutil.rmtree, self._tmp, True)

    def test_normalize_hash_removes_colons(self) -> None:
        self.assertEqual("ABCDEF0123", _normalize_hash("ab:cd:ef:01:23"))
        self.assertEqual("", _normalize_hash(None))

    def test_no_stale_cert_when_only_current_exists(self) -> None:
        with mock.patch("cog.certs._list_cert_hashes", return_value=[self.current]):
            count, message = remove_stale_trust(self.cert_path, TRUST_USER)
        self.assertEqual(0, count)
        self.assertIn("沒有需要清理", message)

    def test_stale_certs_are_deleted_by_hash(self) -> None:
        stale = ["AAAA1111", "BBBB2222"]
        captured: dict = {}
        real_run = certs_module._run

        def fake_run(cmd, **kwargs):
            # openssl 的呼叫要放行，否則連憑證指紋都讀不到。
            if cmd and cmd[0].endswith("openssl"):
                return real_run(cmd, **kwargs)
            captured["cmd"] = cmd
            import subprocess
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch("cog.certs._list_cert_hashes", return_value=[self.current] + stale):
            with mock.patch("cog.certs._run", fake_run):
                count, message = remove_stale_trust(self.cert_path, TRUST_USER)
        self.assertEqual(2, count)
        self.assertIn("2 張舊憑證", message)
        joined = " ".join(captured["cmd"])
        for value in stale:
            self.assertIn(f"-Z {value}", joined)
        self.assertNotIn(f"-Z {self.current}", joined,
                         "目前這張憑證不能被刪掉")

    def test_install_trust_cleans_stale_after_success(self) -> None:
        calls: list = []
        real_run = certs_module._run

        def fake_run(cmd, **kwargs):
            if cmd and cmd[0].endswith("openssl"):
                return real_run(cmd, **kwargs)
            import subprocess
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch("cog.certs._run", fake_run):
            with mock.patch("cog.certs.remove_stale_trust",
                            side_effect=lambda *a, **k: (calls.append("cleanup"), (1, "已清掉 1 張舊憑證。"))[1]):
                ok, message = install_trust(self.cert_path, TRUST_USER)
        self.assertTrue(ok, message)
        self.assertTrue(calls, "安裝信任後必須順手清理舊憑證")
        self.assertIn("舊憑證", message)

    def test_remove_trust_also_deletes_same_named_certs(self) -> None:
        captured: dict = {}
        real_run = certs_module._run

        def fake_run(cmd, **kwargs):
            if cmd and cmd[0].endswith("openssl"):
                return real_run(cmd, **kwargs)
            captured["cmd"] = cmd
            import subprocess
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch("cog.certs._run", fake_run):
            ok, message = remove_trust(self.cert_path, TRUST_USER)
        self.assertTrue(ok, message)
        self.assertIn("delete-certificate", " ".join(captured["cmd"]))
        self.assertIn("舊憑證", message)


class TestAppleScriptEscaping(unittest.TestCase):
    def test_quotes_are_escaped(self) -> None:
        self.assertEqual(r'"say \"hi\""', _osascript_literal('say "hi"'))

    def test_backslash_is_escaped_before_quote(self) -> None:
        self.assertEqual(r'"a\\b\"c"', _osascript_literal('a\\b"c'))

    def test_plain_text_is_unchanged(self) -> None:
        self.assertEqual('"security add"', _osascript_literal("security add"))


class TestTrustFailureMessage(unittest.TestCase):
    def test_empty_output(self) -> None:
        message = _trust_failure("安裝系統信任", "", "cmd")
        self.assertIn("未取得錯誤訊息", message)

    def test_first_line_only(self) -> None:
        message = _trust_failure("安裝系統信任", "第一行\n第二行\n第三行", "cmd")
        self.assertIn("第一行", message)
        self.assertNotIn("第二行", message)


class TestCertificateGeneration(TempHomeTestCase):
    """憑證本身。"""

    def test_generated_certificate_contains_requested_ips(self) -> None:
        info = generate_self_signed(ips=["192.168.0.54"], dns_names=["localhost"])
        self.assertTrue(info.exists)
        self.assertIn("IP Address:192.168.0.54", info.san)
        self.assertIn("DNS:localhost", info.san)
        # openssl 的 SAN 寫法是 "IP Address:"，只比對 "IP:" 會永遠抓不到 IP
        self.assertEqual(["192.168.0.54"], cert_covered_ips(info.cert_path))

    def test_certificate_info_is_parsed(self) -> None:
        info = generate_self_signed(ips=["127.0.0.1"], dns_names=["localhost"])
        parsed = certificate_info(info.cert_path)
        self.assertTrue(parsed.subject)
        self.assertTrue(parsed.not_after)
        self.assertTrue(parsed.fingerprint_sha256)


if __name__ == "__main__":
    unittest.main()
