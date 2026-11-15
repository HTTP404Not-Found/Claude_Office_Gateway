"""驗收測試（對應需求「測試與驗收」章節）。

涵蓋項目：
  - 有效及無效 API Key（對真實的本機 HTTP 上游實際送出請求）
  - 錯誤 Base URL、模型不存在、逾時、斷線與速率限制
  - 應用程式退出後的清理（不留背景程序、連接埠確實釋放）
  - API 設定的儲存、重新載入與刪除（服務層層級）

這些測試全部在 127.0.0.1 上執行，不連任何外部服務，也不會動到使用者真正的金鑰。
"""
from __future__ import annotations

import json
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from cog import service as service_module
from cog.models import API_FORMAT_ANTHROPIC, BIND_LOOPBACK, EndpointProfile
from cog.service import GatewayService
from cog.tester import classify_upstream_error, test_upstream
from cog.upstream import UpstreamClient, UpstreamError

from tests.helpers import TempHomeTestCase

VALID_KEY = "sk-valid-key-123456"
MODEL_ID = "MiniMax-M2.7"


def free_port() -> int:
    """取得一個目前沒有人使用的本機連接埠。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _MockUpstreamHandler(BaseHTTPRequestHandler):
    """可精準控制回應的假上游（走真實 TCP/HTTP）。"""

    protocol_version = "HTTP/1.1"
    server_version = "MockUpstream"

    def log_message(self, *args: Any) -> None:  # 保持測試輸出乾淨
        pass

    @property
    def config(self) -> Dict[str, Any]:
        return self.server.config  # type: ignore[attr-defined]

    def _authorized(self) -> bool:
        expected = self.config.get("api_key") or VALID_KEY
        provided = self.headers.get("x-api-key") or ""
        if not provided:
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
        return provided == expected

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        return self.rfile.read(length) if length > 0 else b""

    def _send_json(self, status: int, payload: Dict[str, Any],
                   extra_headers: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _pre_response(self) -> bool:
        """套用延遲與斷線設定；回傳 False 表示已經中斷連線。"""
        config = self.config
        delay = float(config.get("delay") or 0.0)
        if delay:
            time.sleep(delay)
        if config.get("drop_connection"):
            self.close_connection = True
            try:
                self.connection.close()
            except OSError:
                pass
            return False
        return True

    def do_GET(self) -> None:
        if not self._pre_response():
            return
        config = self.config
        if self.path.endswith("/v1/models"):
            if not self._authorized():
                self._send_json(401, {"error": {"type": "authentication_error",
                                                "message": "invalid api key"}})
                return
            status = int(config.get("models_status") or 200)
            if status != 200:
                self._send_json(status, {"error": {"message": "models unavailable"}})
                return
            self._send_json(200, {"data": [{"id": MODEL_ID}, {"id": "MiniMax-M1"}]})
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        raw = self._read_body()
        if not self._pre_response():
            return
        config = self.config
        if not self._authorized():
            self._send_json(401, {"error": {"type": "authentication_error",
                                            "message": "invalid api key"}})
            return
        status = int(config.get("message_status") or 200)
        if status != 200:
            self._send_json(status, config.get("message_body") or {"error": {"message": "boom"}},
                            config.get("extra_headers"))
            return
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {}
        self._send_json(200, {
            "id": "msg_mock",
            "type": "message",
            "role": "assistant",
            "model": payload.get("model", MODEL_ID),
            "content": [{"type": "text", "text": "pong"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })


class MockUpstream:
    """可控的假上游伺服器。"""

    def __init__(self, **config: Any) -> None:
        self.config: Dict[str, Any] = {"api_key": VALID_KEY}
        self.config.update(config)
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> "MockUpstream":
        server = ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstreamHandler)
        server.daemon_threads = True
        server.config = self.config  # type: ignore[attr-defined]
        # 測試刻意中斷連線時，伺服器端會看到 ConnectionResetError；
        # 這是預期行為，不印出 traceback 以免混淆測試輸出。
        server.handle_error = lambda *args: None  # type: ignore[method-assign]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                                  daemon=True, name="cog-mock-upstream")
        thread.start()
        self._server = server
        self._thread = thread
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class MemoryKeychain:
    """記憶體金鑰，避免測試寫進使用者真正的 Keychain。"""

    def __init__(self) -> None:
        self.items: Dict[str, str] = {}

    def get(self, account: str, service: str = "") -> Optional[str]:
        return self.items.get(account)

    def set(self, account: str, secret: str, service: str = "") -> None:
        self.items[account] = secret

    def delete(self, account: str, service: str = "") -> bool:
        return self.items.pop(account, None) is not None


def make_profile(base_url: str, timeout: float = 5.0) -> EndpointProfile:
    return EndpointProfile(
        name="Mock 上游",
        provider="測試",
        api_format=API_FORMAT_ANTHROPIC,
        base_url=base_url,
        model_id=MODEL_ID,
        timeout=timeout,
    )


class TestApiKeyValidation(unittest.TestCase):
    """有效及無效 API Key。"""

    def setUp(self) -> None:
        self.upstream = MockUpstream().start()
        self.addCleanup(self.upstream.stop)

    def test_valid_key_passes_all_checks(self) -> None:
        results = test_upstream(make_profile(self.upstream.base_url), VALID_KEY, timeout=10)
        self.assertTrue(results, "應該有測試結果")
        for result in results:
            self.assertTrue(result.ok, f"{result.name} 失敗：{result.detail} / {result.hint}")
        self.assertIn("MiniMax-M2.7", results[0].detail)

    def test_invalid_key_is_rejected_with_actionable_hint(self) -> None:
        results = test_upstream(make_profile(self.upstream.base_url), "sk-wrong-key", timeout=10)
        self.assertTrue(results)
        self.assertFalse(any(r.ok for r in results), "錯誤金鑰不應該有任何一項通過")
        for result in results:
            self.assertIn("401", result.detail)
            self.assertIn("金鑰", result.hint)

    def test_missing_key_is_reported_before_any_request(self) -> None:
        results = test_upstream(make_profile(self.upstream.base_url), "", timeout=10)
        self.assertEqual(1, len(results))
        self.assertFalse(results[0].ok)
        self.assertIn("尚未設定 API Key", results[0].detail)

    def test_blank_base_url_is_reported(self) -> None:
        results = test_upstream(make_profile(""), VALID_KEY, timeout=10)
        self.assertEqual(1, len(results))
        self.assertFalse(results[0].ok)
        self.assertIn("base URL", results[0].hint)

    def test_credential_is_sent_in_the_expected_header(self) -> None:
        """Anthropic 格式必須用 x-api-key 送金鑰。"""
        profile = make_profile(self.upstream.base_url)
        client = UpstreamClient(profile.base_url, api_key=VALID_KEY,
                                api_format=API_FORMAT_ANTHROPIC)
        response = client.request_json("POST", "/v1/messages",
                                       {"model": MODEL_ID, "max_tokens": 8,
                                        "messages": [{"role": "user", "content": "ping"}]},
                                       {"x-api-key": VALID_KEY,
                                        "anthropic-version": "2023-06-01"})
        self.assertEqual(200, response.status)
        self.assertEqual("pong", response.json()["content"][0]["text"])


class TestUpstreamErrorScenarios(unittest.TestCase):
    """錯誤 Base URL、模型不存在、逾時、斷線與速率限制。"""

    def test_malformed_base_url_is_detected(self) -> None:
        for bad in ("", "   ", "api.minimax.io", "ftp://api.minimax.io"):
            with self.subTest(base_url=bad):
                with self.assertRaises(UpstreamError) as ctx:
                    UpstreamClient(bad)
                self.assertEqual("bad_base_url", ctx.exception.kind)
                self.assertIn("Base URL", classify_upstream_error(ctx.exception))

    def test_unreachable_host_reports_dns_error(self) -> None:
        host = "cog-nonexistent-host-9f3a2b.invalid"
        try:
            socket.getaddrinfo(host, 443)
        except socket.gaierror:
            pass
        else:
            self.skipTest("此環境的 DNS 會解析 .invalid 域名，無法測試 DNS 錯誤")
        with self.assertRaises(UpstreamError) as ctx:
            UpstreamClient(f"https://{host}").request_json("GET", "/v1/models")
        self.assertEqual("dns_error", ctx.exception.kind)
        self.assertIn("主機名稱", classify_upstream_error(ctx.exception))

    def test_refused_connection_is_reported(self) -> None:
        port = free_port()
        with self.assertRaises(UpstreamError) as ctx:
            UpstreamClient(f"http://127.0.0.1:{port}").request_json("GET", "/v1/models")
        self.assertEqual("connection_refused", ctx.exception.kind)
        self.assertIn("拒絕連線", classify_upstream_error(ctx.exception))

    def test_timeout_is_reported_with_actionable_hint(self) -> None:
        upstream = MockUpstream(delay=2.0).start()
        self.addCleanup(upstream.stop)
        client = UpstreamClient(upstream.base_url, api_key=VALID_KEY, timeout=0.4)
        with self.assertRaises(UpstreamError) as ctx:
            client.request_json("GET", "/v1/models")
        self.assertEqual("timeout", ctx.exception.kind)
        hint = classify_upstream_error(ctx.exception)
        self.assertIn("逾時", hint)

    def test_timeout_in_connection_test_shows_hint(self) -> None:
        upstream = MockUpstream(delay=2.0).start()
        self.addCleanup(upstream.stop)
        results = test_upstream(make_profile(upstream.base_url, timeout=0.4),
                                VALID_KEY, timeout=0.4)
        self.assertTrue(results)
        self.assertFalse(any(r.ok for r in results))
        self.assertTrue(any("逾時" in r.hint for r in results), [r.hint for r in results])

    def test_dropped_connection_is_reported(self) -> None:
        upstream = MockUpstream(drop_connection=True).start()
        self.addCleanup(upstream.stop)
        client = UpstreamClient(upstream.base_url, api_key=VALID_KEY, timeout=5)
        with self.assertRaises(UpstreamError) as ctx:
            client.request_json("GET", "/v1/models")
        self.assertIn(ctx.exception.kind, ("network_error", "connection_refused"))
        self.assertIn("網路錯誤", classify_upstream_error(ctx.exception))

    def test_rate_limit_is_reported(self) -> None:
        upstream = MockUpstream(
            message_status=429,
            message_body={"error": {"type": "rate_limit_error",
                                    "message": "rate limit exceeded for requests"}},
            extra_headers={"Retry-After": "30"},
        ).start()
        self.addCleanup(upstream.stop)
        results = test_upstream(make_profile(upstream.base_url), VALID_KEY, timeout=10)
        message_result = [r for r in results if "訊息" in r.name]
        self.assertTrue(message_result, [r.name for r in results])
        self.assertFalse(message_result[0].ok)
        self.assertIn("429", message_result[0].detail)
        self.assertIn("速率限制", message_result[0].hint)

    def test_unknown_model_is_reported_as_model_problem(self) -> None:
        upstream = MockUpstream(
            message_status=404,
            message_body={"error": {"type": "not_found_error",
                                    "message": "model: MiniMax-XYZ does not exist"}},
        ).start()
        self.addCleanup(upstream.stop)
        results = test_upstream(make_profile(upstream.base_url), VALID_KEY, timeout=10)
        message_result = [r for r in results if "訊息" in r.name]
        self.assertTrue(message_result)
        self.assertFalse(message_result[0].ok)
        self.assertIn("模型", message_result[0].hint)
        self.assertNotIn("Base URL 請填", message_result[0].hint)

    def test_server_error_is_reported(self) -> None:
        upstream = MockUpstream(message_status=503,
                                message_body={"error": {"message": "unavailable"}}).start()
        self.addCleanup(upstream.stop)
        results = test_upstream(make_profile(upstream.base_url), VALID_KEY, timeout=10)
        self.assertTrue(any("上游伺服器錯誤" in r.hint for r in results), [r.hint for r in results])


class TestProfileLifecycle(TempHomeTestCase):
    """API 設定的新增、儲存、重新載入與刪除（服務層）。"""

    def test_profile_survives_reload_and_can_be_deleted(self) -> None:
        service = GatewayService()
        profile = EndpointProfile(name="第一組", provider="MiniMax",
                                  api_format=API_FORMAT_ANTHROPIC,
                                  base_url="https://api.minimax.io/anthropic",
                                  model_id=MODEL_ID)
        service.profile_store.save(profile)

        # 重新載入：新建服務實例等同 App 重開
        reloaded = GatewayService()
        stored = reloaded.profiles()
        self.assertEqual(1, len(stored))
        self.assertEqual("第一組", stored[0].display_name)
        self.assertEqual(MODEL_ID, stored[0].model_id)
        self.assertEqual("https://api.minimax.io/anthropic", stored[0].base_url)

        self.assertTrue(reloaded.profile_store.delete(profile.id))
        self.assertEqual([], GatewayService().profiles())

    def test_deleted_profile_removes_its_keychain_entry(self) -> None:
        service = GatewayService()
        profile = EndpointProfile(name="要刪除", base_url="https://example.test")
        service.profile_store.save(profile)
        # 刪除設定時必須連帶清除 Keychain 裡的金鑰，避免留下孤兒密碼。
        with mock.patch("cog.store.delete_secret") as deleter:
            service.profile_store.delete(profile.id)
            deleter.assert_called_once()


class TestShutdownCleanup(TempHomeTestCase):
    """應用程式退出後的清理。"""

    def setUp(self) -> None:
        super().setUp()
        self.keychain = MemoryKeychain()
        self.patches = [
            mock.patch.object(service_module, "get_secret", self.keychain.get),
            mock.patch.object(service_module, "set_secret", self.keychain.set),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in self.patches:
            patch.stop()
        super().tearDown()

    def _service_with_profile(self) -> Tuple[GatewayService, EndpointProfile]:
        service = GatewayService()
        profile = EndpointProfile(name="本機測試", provider="測試",
                                  api_format=API_FORMAT_ANTHROPIC,
                                  base_url="http://127.0.0.1:9",
                                  model_id=MODEL_ID, timeout=3.0)
        service.profile_store.save(profile)
        self.keychain.set(profile.key_account, "sk-local-test")
        service.settings.port = free_port()
        service.settings.use_tls = False
        service.settings.bind_mode = BIND_LOOPBACK
        service.save_settings(service.settings)
        return service, profile

    def test_shutdown_stops_server_and_releases_port(self) -> None:
        service, _ = self._service_with_profile()
        ok, message = service.start()
        self.assertTrue(ok, message)
        self.assertTrue(service.is_running())
        port = service.runtime_info().port
        self.assertGreater(port, 0)

        service.shutdown()

        self.assertFalse(service.is_running())
        self.assertFalse(service.runtime_info().running)
        # 連接埠確實釋放：可以立刻重新綁定
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
        # 沒有留下背景執行緒
        leftovers = [t.name for t in threading.enumerate()
                     if t.name.startswith("cog-") and t.is_alive()]
        self.assertEqual([], leftovers)

    def test_shutdown_without_running_gateway_is_safe(self) -> None:
        service, _ = self._service_with_profile()
        service.shutdown()  # 不應該丟出例外
        self.assertFalse(service.is_running())

    def test_start_requires_api_key(self) -> None:
        service, profile = self._service_with_profile()
        self.keychain.items.pop(profile.key_account, None)
        ok, message = service.start()
        self.assertFalse(ok)
        self.assertIn("API Key", message)
        self.assertFalse(service.is_running())

    def test_start_requires_base_url(self) -> None:
        service, profile = self._service_with_profile()
        profile.base_url = ""
        service.profile_store.save(profile)
        ok, message = service.start()
        self.assertFalse(ok)
        self.assertIn("Base URL", message)
        self.assertFalse(service.is_running())

    def test_double_start_is_rejected(self) -> None:
        service, _ = self._service_with_profile()
        ok, _ = service.start()
        self.assertTrue(ok)
        ok_again, message = service.start()
        self.assertFalse(ok_again)
        self.assertIn("已在執行中", message)
        service.shutdown()

    def test_stop_after_shutdown_is_idempotent(self) -> None:
        service, _ = self._service_with_profile()
        service.start()
        service.shutdown()
        ok, message = service.stop()
        self.assertFalse(ok)
        self.assertIn("尚未啟動", message)


if __name__ == "__main__":
    unittest.main()


class TestAutoStartGateway(TempHomeTestCase):
    """開啟 App 時自動啟動 Gateway（外plug 需要 Gateway 一直開著）。"""

    def setUp(self) -> None:
        super().setUp()
        self.keychain = MemoryKeychain()
        self.patches = [
            mock.patch.object(service_module, "get_secret", self.keychain.get),
            mock.patch.object(service_module, "set_secret", self.keychain.set),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in self.patches:
            patch.stop()
        super().tearDown()

    def _service(self) -> GatewayService:
        service = GatewayService()
        profile = EndpointProfile(name="自動啟動測試", provider="測試",
                                  api_format=API_FORMAT_ANTHROPIC,
                                  base_url="http://127.0.0.1:9", model_id=MODEL_ID, timeout=3.0)
        service.profile_store.save(profile)
        self.keychain.set(profile.key_account, "sk-local-test")
        service.settings.port = free_port()
        service.settings.use_tls = False
        service.settings.bind_mode = BIND_LOOPBACK
        service.save_settings(service.settings)
        return service

    def test_disabled_by_default(self) -> None:
        service = self._service()
        self.assertFalse(service.settings.auto_start_gateway)
        ok, message = service.auto_start_gateway()
        self.assertFalse(ok)
        self.assertEqual("", message)
        self.assertFalse(service.is_running())

    def test_enabled_starts_the_gateway(self) -> None:
        service = self._service()
        service.settings.auto_start_gateway = True
        service.save_settings(service.settings)
        ok, message = service.auto_start_gateway()
        self.addCleanup(service.shutdown)
        self.assertTrue(ok, message)
        self.assertTrue(service.is_running())

    def test_setting_is_persisted(self) -> None:
        service = self._service()
        service.settings.auto_start_gateway = True
        service.save_settings(service.settings)
        self.assertTrue(GatewayService().settings.auto_start_gateway)
