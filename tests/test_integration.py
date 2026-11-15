"""端對端整合測試：模擬換一台 Mac 的完整流程。

涵蓋：舊機匯出 → 新機匯入 → 產生新憑證 → 啟動 HTTPS Gateway → CORS 預檢 → 實際請求。
"""
from __future__ import annotations

import json
import os
import ssl
import unittest
from http.client import HTTPSConnection
from pathlib import Path
from typing import Dict, Tuple

from cog.gateway import GatewayOptions, GatewayServer
from cog.models import EndpointProfile
from cog.netinfo import lan_ipv4
from cog.paths import certs_dir
from cog.portability import certificate_covers, cert_covered_ips, ensure_certificate, export_settings
from cog.service import GatewayService
from cog.upstream import UpstreamClient

from tests.helpers import FakeUpstream

ORIGIN = "https://pivot.claude.ai"
TOKEN = "e2e-token"


class TestCrossMachineJourney(unittest.TestCase):
    """舊 Mac → 新 Mac 的完整搬移旅程。"""

    def setUp(self) -> None:
        self._tmp = Path(__import__("tempfile").mkdtemp(prefix="cog-e2e-"))
        self._old_home = os.environ.get("CLAUDE_OFFICE_GATEWAY_HOME")
        os.environ["CLAUDE_OFFICE_GATEWAY_HOME"] = str(self._tmp / "new-mac")

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("CLAUDE_OFFICE_GATEWAY_HOME", None)
        else:
            os.environ["CLAUDE_OFFICE_GATEWAY_HOME"] = self._old_home
        import shutil
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _export_from_old_mac(self) -> Path:
        """模擬舊 Mac 匯出的設定檔（不含金鑰）。"""
        old_home = self._tmp / "old-mac"
        old_home.mkdir(parents=True, exist_ok=True)
        os.environ["CLAUDE_OFFICE_GATEWAY_HOME"] = str(old_home)
        try:
            profile = EndpointProfile(name="MiniMax", provider="minimax",
                                      base_url="https://api.minimax.test/anthropic",
                                      model_id="MiniMax-M2.7")
            target = self._tmp / "old-mac-export.json"
            export_settings(target, {"profiles": [profile.to_dict()]},
                            {"port": 9443, "use_tls": True, "bind_mode": "lan",
                             "allowed_origins": [ORIGIN], "ip_allowlist": [],
                             "upstream_mode": "direct", "local_proxy_base_url": "",
                             "request_timeout": 45.0, "verify_upstream_tls": True,
                             "max_log_entries": 200,
                             "model_aliases": {"claude-sonnet-4-6": "MiniMax-M2.7"},
                             "trust_scope": "system", "active_profile_id": profile.id,
                             "log_request_bodies": False})
            return target
        finally:
            os.environ["CLAUDE_OFFICE_GATEWAY_HOME"] = str(self._tmp / "new-mac")

    def test_full_journey(self) -> None:
        export_file = self._export_from_old_mac()

        # --- 新機匯入 ---
        service = GatewayService()
        plan = service.plan_migration(str(export_file))
        self.assertEqual(1, plan["profile_count"])

        report = service.apply_migration(str(export_file))
        self.assertEqual(1, report["imported_profiles"])
        self.assertTrue(report["certificate_regenerated"])

        # --- 設定有帶過來 ---
        self.assertEqual(9443, service.settings.port)
        self.assertEqual(["https://pivot.claude.ai"], service.settings.allowed_origins)
        self.assertEqual({"claude-sonnet-4-6": "MiniMax-M2.7"},
                         service.settings.model_aliases)

        # --- 憑證是為新機產生的 ---
        cert_path = certs_dir() / "gateway-cert.pem"
        self.assertTrue(cert_path.exists())
        local_ips = lan_ipv4()
        if local_ips:
            covered = cert_covered_ips(str(cert_path))
            for ip in local_ips:
                self.assertIn(ip, covered, "憑證沒有涵蓋本機區網 IP")
            ok, message = certificate_covers(str(cert_path), local_ips, ["localhost"])
            self.assertTrue(ok, message)

        # --- 金鑰沒有跟著搬過來（必須重新輸入） ---
        profile = service.profiles()[0]
        self.assertEqual("", service.api_key_for(profile))

        # --- 用真實憑證啟動 HTTPS Gateway ---
        upstream = FakeUpstream(body=json.dumps({"ok": True}).encode())
        options = GatewayOptions(
            host="127.0.0.1", port=0, use_tls=True,
            cert_path=str(cert_path), key_path=str(certs_dir() / "gateway-key.pem"),
            token=TOKEN, require_token=True, allowed_origins=[ORIGIN],
            model_aliases={"claude-sonnet-4-6": "MiniMax-M2.7"},
            fallback_model="MiniMax-M2.7", upstream=upstream,
        )
        server = GatewayServer(options)
        server.start()
        self.addCleanup(server.stop)
        port = server.info().port

        # --- HTTPS 下的 CORS 預檢（Office 外掛實際會做的事） ---
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        conn = HTTPSConnection("127.0.0.1", port, timeout=10, context=context)
        try:
            conn.request("OPTIONS", "/v1/messages", headers={
                "Origin": ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers":
                    "x-api-key, content-type, anthropic-version, anthropic-beta",
            })
            response = conn.getresponse()
            response.read()
            self.assertEqual(204, response.status)
            headers = {k.lower(): v for k, v in response.getheaders()}
            self.assertEqual(ORIGIN, headers.get("access-control-allow-origin"))
            for required in ("x-api-key", "anthropic-version", "anthropic-beta"):
                self.assertIn(required, headers.get("access-control-allow-headers", ""))
        finally:
            conn.close()

        # --- 實際請求會被轉送並完成模型映射 ---
        conn = HTTPSConnection("127.0.0.1", port, timeout=10, context=context)
        try:
            conn.request("POST", "/v1/messages",
                         body=json.dumps({"model": "claude-sonnet-4-6",
                                          "messages": [{"role": "user", "content": "嗨"}]}).encode(),
                         headers={"Origin": ORIGIN,
                                  "Authorization": f"Bearer {TOKEN}",
                                  "Content-Type": "application/json",
                                  "anthropic-version": "2023-06-01"})
            response = conn.getresponse()
            payload = response.read()
            self.assertEqual(200, response.status)
        finally:
            conn.close()

        self.assertEqual(1, len(upstream.requests))
        sent = json.loads(upstream.requests[0]["body"].decode())
        self.assertEqual("MiniMax-M2.7", sent["model"])
        self.assertEqual("2023-06-01",
                         upstream.requests[0]["headers"].get("anthropic-version"))

    def test_upstream_client_only_merges_given_headers(self) -> None:
        """UpstreamClient 本身只負責合併標頭，金鑰由 Gateway 層決定怎麼加。"""
        client = UpstreamClient("https://api.minimax.test/anthropic",
                                api_key="sk-test-key", api_format="anthropic")
        headers = client.build_headers({"anthropic-version": "2023-06-01"})
        self.assertEqual("2023-06-01", headers.get("anthropic-version"))
        self.assertNotIn("x-api-key", headers)


if __name__ == "__main__":
    unittest.main()
