"""Gateway 行為測試：CORS、預檢、認證、上游轉送、模型映射、串流。"""
from __future__ import annotations

import json
import unittest

from cog.gateway import GatewayError, GatewayOptions, GatewayServer
from cog.models import API_FORMAT_OPENAI

from tests.helpers import FakeUpstream, http_request

ORIGIN = "https://pivot.claude.ai"
TOKEN = "test-token-123"


class GatewayTestCase(unittest.TestCase):
    """共用的 Gateway 啟動／關閉流程（測試中用 HTTP，避免憑證複雜度）。"""

    upstream: FakeUpstream

    def make_server(self, **kwargs) -> GatewayServer:
        options = GatewayOptions(
            host="127.0.0.1",
            port=0,  # 由系統分配空埠，避免測試互相衝突
            use_tls=False,
            token=TOKEN,
            require_token=True,
            allowed_origins=[ORIGIN],
            upstream=self.upstream,
            **kwargs,
        )
        server = GatewayServer(options)
        server.start()
        self.addCleanup(server.stop)
        return server

    def auth_headers(self, token: str = TOKEN) -> dict:
        return {"Authorization": f"Bearer {token}"}


class TestCorsAndPreflight(GatewayTestCase):
    """Office WebView 的預檢一定會帶這些標頭，缺一個就連不上。"""

    def setUp(self) -> None:
        self.upstream = FakeUpstream()
        self.server = self.make_server()
        self.port = self.server.info().port

    def test_preflight_returns_204(self) -> None:
        status, headers, _ = http_request(
            self.port, "OPTIONS", "/v1/messages",
            headers={
                "Origin": ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "x-api-key, content-type, anthropic-version, anthropic-beta",
            })
        self.assertEqual(204, status)

    def test_preflight_allows_required_headers(self) -> None:
        """MiniMax 的 CORS 白名單缺的正是這幾個標頭。"""
        _, headers, _ = http_request(
            self.port, "OPTIONS", "/v1/messages",
            headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"})
        allow = headers.get("access-control-allow-headers", "")
        for required in ("x-api-key", "anthropic-version", "anthropic-beta"):
            self.assertIn(required, allow)

    def test_preflight_returns_private_network_header(self) -> None:
        """公開網域要存取本機／區網位址時，瀏覽器要求這個標頭。"""
        status, headers, _ = http_request(self.port, "OPTIONS", "/v1/messages", headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-api-key, anthropic-version",
            "Access-Control-Request-Private-Network": "true",
        })
        self.assertEqual(204, status)
        self.assertEqual("true", headers.get("access-control-allow-private-network", "").lower())

    def test_preflight_allows_headers_the_client_asked_for(self) -> None:
        """Anthropic SDK 會帶 x-stainless-* 等自訂標頭，少一個就整個被擋。"""
        requested = ("x-api-key, anthropic-version, anthropic-beta, content-type, "
                     "x-stainless-lang, x-stainless-package-version")
        status, headers, _ = http_request(self.port, "OPTIONS", "/v1/messages", headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": requested,
        })
        self.assertEqual(204, status)
        allowed = headers.get("access-control-allow-headers", "").lower()
        for item in requested.split(","):
            self.assertIn(item.strip().lower(), allowed)

    def test_non_preflight_responses_do_not_need_private_network(self) -> None:
        status, headers, _ = http_request(self.port, "GET", "/health")
        self.assertEqual(200, status)
        self.assertNotIn("access-control-allow-private-network", headers)

    def test_every_response_has_cors_origin(self) -> None:
        """包括 401、404、403 等錯誤回應，都必須帶 CORS 標頭。"""
        cases = [
            ("GET", "/health", None, self.auth_headers()),
            ("GET", "/v1/models", None, self.auth_headers()),
            ("GET", "/nope", None, self.auth_headers()),
            ("POST", "/v1/messages", b"{}", self.auth_headers()),
            ("GET", "/v1/models", None, {"Authorization": "Bearer wrong"}),
            ("POST", "/v1/messages", b"not-json", self.auth_headers()),
            ("GET", "/v1/models", None, {}),
        ]
        for method, path, body, extra in cases:
            headers = {"Origin": ORIGIN}
            headers.update(extra)
            status, resp_headers, _ = http_request(self.port, method, path, body=body, headers=headers)
            self.assertEqual(ORIGIN, resp_headers.get("access-control-allow-origin"),
                             f"{method} {path} → {status} 缺少 CORS 標頭")

    def test_disallowed_origin_is_not_echoed(self) -> None:
        _, headers, _ = http_request(self.port, "GET", "/health",
                                     headers={"Origin": "https://evil.example"})
        self.assertNotEqual("https://evil.example", headers.get("access-control-allow-origin"))


class TestAuthorization(GatewayTestCase):
    def setUp(self) -> None:
        self.upstream = FakeUpstream()
        self.server = self.make_server()
        self.port = self.server.info().port

    def test_missing_token_returns_401(self) -> None:
        status, _, _ = http_request(self.port, "GET", "/v1/models")
        self.assertEqual(401, status)

    def test_wrong_token_returns_401(self) -> None:
        status, _, _ = http_request(self.port, "GET", "/v1/models",
                                    headers=self.auth_headers("wrong"))
        self.assertEqual(401, status)

    def test_valid_token_is_accepted(self) -> None:
        status, _, _ = http_request(self.port, "GET", "/v1/models",
                                    headers=self.auth_headers())
        self.assertEqual(200, status)

    def test_health_needs_no_token(self) -> None:
        status, _, _ = http_request(self.port, "GET", "/health")
        self.assertEqual(200, status)

    def test_ip_allowlist_blocks_other_ips(self) -> None:
        server = self.make_server(ip_allowlist=["10.99.99.99"])
        status, _, _ = http_request(server.info().port, "GET", "/v1/models",
                                    headers=self.auth_headers())
        self.assertEqual(403, status)


class TestUpstreamForwarding(GatewayTestCase):
    def setUp(self) -> None:
        self.upstream = FakeUpstream()
        self.server = self.make_server()
        self.port = self.server.info().port

    def test_anthropic_version_is_forwarded(self) -> None:
        """外掛送來的 anthropic-version 必須原封不動轉給上游。"""
        http_request(self.port, "POST", "/v1/messages",
                     body=json.dumps({"model": "claude-sonnet-4-6", "messages": []}).encode(),
                     headers={**self.auth_headers(),
                              "Content-Type": "application/json",
                              "anthropic-version": "2023-06-01"})
        self.assertEqual(1, len(self.upstream.requests))
        self.assertEqual("2023-06-01",
                         self.upstream.requests[0]["headers"].get("anthropic-version"))

    def test_anthropic_version_defaults_when_missing(self) -> None:
        http_request(self.port, "POST", "/v1/messages",
                     body=json.dumps({"model": "claude-sonnet-4-6", "messages": []}).encode(),
                     headers={**self.auth_headers(), "Content-Type": "application/json"})
        self.assertEqual("2023-06-01",
                         self.upstream.requests[0]["headers"].get("anthropic-version"))

    def test_model_alias_is_mapped_to_upstream_name(self) -> None:
        """外掛只能送 Claude 系列名稱，Gateway 負責換成上游真正模型。"""
        server = self.make_server(model_aliases={"claude-sonnet-4-6": "MiniMax-M2.7"},
                                  fallback_model="MiniMax-M2.7")
        http_request(server.info().port, "POST", "/v1/messages",
                     body=json.dumps({"model": "claude-sonnet-4-6", "messages": []}).encode(),
                     headers={**self.auth_headers(), "Content-Type": "application/json"})
        payload = json.loads(self.upstream.requests[0]["body"].decode())
        self.assertEqual("MiniMax-M2.7", payload["model"])

    def test_upstream_error_is_forwarded(self) -> None:
        self.upstream.status = 429
        self.upstream.body = b'{"error":"rate limited"}'
        status, _, payload = http_request(self.port, "POST", "/v1/messages",
                                          body=json.dumps({"model": "claude-sonnet-4-6"}).encode(),
                                          headers={**self.auth_headers(),
                                                   "Content-Type": "application/json"})
        self.assertEqual(429, status)
        self.assertEqual("upstream_error", json_body_type(payload))

    def test_invalid_json_returns_400(self) -> None:
        status, _, _ = http_request(self.port, "POST", "/v1/messages", body=b"{not json",
                                    headers={**self.auth_headers(),
                                             "Content-Type": "application/json"})
        self.assertEqual(400, status)

    def test_models_endpoint_lists_exposed_names(self) -> None:
        server = self.make_server(model_aliases={"claude-sonnet-4-6": "MiniMax-M2.7"},
                                  fallback_model="MiniMax-M2.7")
        status, _, payload = http_request(server.info().port, "GET", "/v1/models",
                                          headers=self.auth_headers())
        self.assertEqual(200, status)
        ids = [item["id"] for item in json.loads(payload.decode())["data"]]
        self.assertIn("claude-sonnet-4-6", ids)
        self.assertNotIn("MiniMax-M2.7", ids)


class TestStreaming(GatewayTestCase):
    def setUp(self) -> None:
        chunks = [
            b"event: message_start\ndata: {\"type\":\"message_start\"}\n\n",
            b"event: content_block_delta\ndata: {\"type\":\"content_block_delta\"}\n\n",
            b"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
        ]
        self.upstream = FakeUpstream(
            headers=[("content-type", "text/event-stream")],
            stream_chunks=chunks)
        self.server = self.make_server()
        self.port = self.server.info().port

    def test_sse_chunks_are_relayed(self) -> None:
        status, headers, payload = http_request(
            self.port, "POST", "/v1/messages",
            body=json.dumps({"model": "claude-sonnet-4-6", "stream": True}).encode(),
            headers={**self.auth_headers(), "Content-Type": "application/json"})
        self.assertEqual(200, status)
        self.assertIn("text/event-stream", headers.get("content-type", ""))
        text = payload.decode()
        self.assertIn("message_start", text)
        self.assertIn("message_stop", text)


class TestUpstreamCredentials(GatewayTestCase):
    """Gateway 的認證標頭必須與外掛送來的 Gateway Token 完全隔離。"""

    def _request(self, server, extra_headers=None):
        headers = {**self.auth_headers(), "Content-Type": "application/json"}
        headers.update(extra_headers or {})
        http_request(server.info().port, "POST", "/v1/messages",
                    body=json.dumps({"model": "claude-sonnet-4-6"}).encode(),
                    headers=headers)

    def test_gateway_token_is_never_forwarded_to_upstream(self) -> None:
        """外掛的 Authorization 內含 Gateway Token，不能外流到上游。"""
        self.upstream = FakeUpstream(api_key="sk-upstream-key")
        server = self.make_server()
        self._request(server)
        sent = self.upstream.requests[0]["headers"]
        self.assertNotIn("Authorization", sent)
        self.assertNotIn("authorization", sent)

    def test_plugin_x_api_key_is_replaced_by_upstream_key(self) -> None:
        """外plug 可能用 x-api-key 帶 Gateway Token，轉送時必須換成上游金鑰。"""
        self.upstream = FakeUpstream(api_key="sk-upstream-key")
        server = self.make_server()
        # x-api-key 帶的是 Gateway Token（用來通過 Gateway 自己的驗證）。
        self._request(server, {"x-api-key": TOKEN})
        sent = self.upstream.requests[0]["headers"]
        self.assertEqual("sk-upstream-key", sent.get("x-api-key"))

    def test_token_can_be_sent_via_x_api_key(self) -> None:
        """Gateway Token 也接受用 x-api-key 送（外掛兩種方式都會用到）。"""
        self.upstream = FakeUpstream(api_key="sk-upstream-key")
        server = self.make_server()
        status, _, _ = http_request(server.info().port, "GET", "/v1/models",
                                    headers={"x-api-key": TOKEN})
        self.assertEqual(200, status)

    def test_gateway_token_is_stripped_even_without_upstream_key(self) -> None:
        """上游沒設金鑰時更要擋下，否則 Token 會進到第三方的日誌。"""
        self.upstream = FakeUpstream(api_key="")
        server = self.make_server()
        self._request(server)
        sent = self.upstream.requests[0]["headers"]
        self.assertNotIn("Authorization", sent)
        self.assertNotIn("authorization", sent)
        self.assertNotIn("x-api-key", sent)

    def test_openai_upstream_gets_bearer_token(self) -> None:
        self.upstream = FakeUpstream(api_key="sk-upstream-key",
                                     body=json.dumps({
                                         "choices": [{"message": {"content": "x"}}],
                                     }).encode())
        server = self.make_server(api_format=API_FORMAT_OPENAI)
        self._request(server)
        sent = self.upstream.requests[0]["headers"]
        self.assertEqual("Bearer sk-upstream-key", sent.get("Authorization"))
        self.assertNotIn("x-api-key", sent)


class TestOpenAIConversion(GatewayTestCase):
    OPENAI_RESPONSE = json.dumps({
        "id": "chatcmpl-1",
        "model": "gpt-4o-mini",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "嗨"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }).encode()

    def setUp(self) -> None:
        self.upstream = FakeUpstream(body=self.OPENAI_RESPONSE)
        self.server = self.make_server(api_format=API_FORMAT_OPENAI)
        self.port = self.server.info().port

    def test_unsupported_openai_feature_returns_501(self) -> None:
        """converter 明確不支援的功能必須回 501，不能假裝成功。"""
        status, _, payload = http_request(
            self.port, "POST", "/v1/messages",
            body=json.dumps({
                "model": "claude-sonnet-4-6",
                "messages": [{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                "data": "AAAA"}}]}],
            }).encode(),
            headers={**self.auth_headers(), "Content-Type": "application/json"})
        self.assertEqual(501, status)
        self.assertEqual("not_implemented_error", json_body_type(payload))

    def test_simple_request_is_converted_to_openai_shape(self) -> None:
        status, _, _ = http_request(
            self.port, "POST", "/v1/messages",
            body=json.dumps({
                "model": "claude-sonnet-4-6",
                "messages": [{"role": "user", "content": "你好"}],
            }).encode(),
            headers={**self.auth_headers(), "Content-Type": "application/json"})
        self.assertEqual(200, status)
        payload = json.loads(self.upstream.requests[0]["body"].decode())
        self.assertEqual("/v1/chat/completions", self.upstream.requests[0]["path"])
        self.assertIn("messages", payload)
        # OpenAI 格式不需要 anthropic-version 標頭。
        self.assertNotIn("anthropic-version", self.upstream.requests[0]["headers"])
        # 回應已被轉成 Anthropic Message 格式。
        _, _, raw = http_request(
            self.port, "POST", "/v1/messages",
            body=json.dumps({"model": "claude-sonnet-4-6",
                             "messages": [{"role": "user", "content": "你好"}]}).encode(),
            headers={**self.auth_headers(), "Content-Type": "application/json"})
        self.assertEqual("message", json.loads(raw.decode())["type"])


class TestLifecycle(unittest.TestCase):
    def test_port_conflict_is_reported(self) -> None:
        first = GatewayServer(GatewayOptions(host="127.0.0.1", port=0, use_tls=False,
                                            token=TOKEN, upstream=FakeUpstream()))
        first.start()
        self.addCleanup(first.stop)
        port = first.info().port
        second = GatewayServer(GatewayOptions(host="127.0.0.1", port=port, use_tls=False,
                                             token=TOKEN, upstream=FakeUpstream()))
        with self.assertRaises(GatewayError) as ctx:
            second.start()
        self.assertIn(str(port), str(ctx.exception))

    def test_start_without_token_fails(self) -> None:
        server = GatewayServer(GatewayOptions(host="127.0.0.1", port=0, use_tls=False,
                                              token="", require_token=True))
        with self.assertRaises(GatewayError):
            server.start()

    def test_stop_is_idempotent(self) -> None:
        server = GatewayServer(GatewayOptions(host="127.0.0.1", port=0, use_tls=False,
                                              token=TOKEN, upstream=FakeUpstream()))
        server.start()
        server.stop()
        server.stop()
        self.assertFalse(server.running)


def json_body_type(payload: bytes) -> str:
    data = json.loads(payload.decode())
    return data.get("error", {}).get("type", "")


if __name__ == "__main__":
    unittest.main()
