"""本機 Gateway HTTP 伺服器。

Office 外掛的 WebView 對本機／第三方端點有三道限制，本模組逐一處理：
  1. CORS     → 每一個回應（含 OPTIONS 與所有錯誤）都帶 Access-Control-Allow-Origin
  2. 混合內容 → 必須走 HTTPS（由 certs.py 提供自簽憑證）
  3. token    → 只接受 Gateway 自己發出的 token，真正的上游金鑰留在 Keychain

同時提供模型名稱映射（claude-* → 上游實際模型）與 SSE 串流直通。
"""
from __future__ import annotations

import errno
import hmac
import json
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple

from .converter import (
    ConversionError,
    anthropic_request_to_openai,
    openai_response_to_anthropic,
    openai_stream_to_anthropic,
)
from .compat import detect_repair_kind, repair_anthropic_payload
from .diagnostics import LogEntry, LogStore, redact_headers
from .hints import short_status_hint
from .mapping import exposed_model_ids, resolve_model
from .models import API_FORMAT_ANTHROPIC, API_FORMAT_OPENAI, GatewayRuntimeInfo
from .upstream import UpstreamClient, UpstreamError

ANTHROPIC_VERSION_DEFAULT = "2023-06-01"
ALLOW_HEADERS = "x-api-key, authorization, content-type, anthropic-version, anthropic-beta"
ALLOW_METHODS = "GET, POST, OPTIONS"
# 不轉送給上游的標頭（瀏覽器／代理相關，避免上游拒絕或洩漏來源）
HOP_BY_HOP = {
    "origin", "referer", "host", "connection", "content-length", "accept-encoding",
    "user-agent", "sec-fetch-mode", "sec-fetch-site", "sec-fetch-dest",
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform", "upgrade-insecure-requests",
}


class GatewayError(RuntimeError):
    """Gateway 啟動或執行錯誤。"""


@dataclass
class GatewayOptions:
    host: str = "127.0.0.1"
    port: int = 8443
    use_tls: bool = True
    cert_path: str = ""
    key_path: str = ""
    token: str = ""
    require_token: bool = True
    allowed_origins: List[str] = field(default_factory=lambda: ["https://pivot.claude.ai"])
    ip_allowlist: List[str] = field(default_factory=list)
    model_aliases: Dict[str, str] = field(default_factory=dict)
    fallback_model: str = ""
    upstream: Optional[UpstreamClient] = None
    api_format: str = API_FORMAT_ANTHROPIC
    timeout: float = 120.0
    log_store: Optional[LogStore] = None
    anthropic_version: str = ANTHROPIC_VERSION_DEFAULT


class _GatewayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address) -> None:  # pragma: no cover - 連線層雜訊
        # 連線被客戶端直接關閉是正常現象，不印出 traceback。
        return


class GatewayRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ClaudeOfficeGateway"
    sys_version = ""

    # --- 基本工具 ---------------------------------------------------------
    @property
    def options(self) -> GatewayOptions:
        return self.server.options  # type: ignore[attr-defined]

    @property
    def log_store(self) -> LogStore:
        return self.server.log_store  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        """關掉預設的 stderr 輸出，改由 LogStore 記錄。"""
        return

    def _record(self, entry: LogEntry) -> None:
        self.log_store.add(entry)

    def _request_note(self, requested_model: str, target: str,
                      repairs: Optional[List[str]] = None) -> str:
        """日誌註記：實際用到的模型 + 為了相容性做過的修正。

        「改了模型但 Gateway 還在用舊模型」這種問題，只有把映射結果寫下來
        才查得到，所以這行是診斷 400 的第一條線索。
        """
        note = f"模型 {requested_model} → {target}"
        if repairs:
            note += "；已修正：" + "；".join(repairs[:5])
        return note

    def _cors_headers(self) -> Dict[str, str]:
        """組出 CORS 回應標頭。

        瀏覽器（WebKit / Chromium）對預檢的要求比想像中嚴格，兩個地方一定要對：
          1. 預檢要求的標頭必須全部列在 Access-Control-Allow-Headers。
             Office 外掛走 Anthropic SDK，會帶 x-stainless-* 等自訂標頭，
             少列一個，瀏覽器就直接判定 CORS 失敗（外掛顯示為「連線錯誤」）。
          2. 公開網域（本例 https://pivot.claude.ai）要存取區網／loopback 位址時，
             瀏覽器會要求 Access-Control-Allow-Private-Network: true，
             沒有這個標頭同樣直接擋掉。
        """
        origin = self.headers.get("Origin") or ""
        allowed = [o for o in self.options.allowed_origins if o]
        if origin and (origin in allowed or "*" in allowed):
            allow_origin = origin
        elif allowed:
            allow_origin = allowed[0]
        else:
            allow_origin = "*"

        allow_headers = ALLOW_HEADERS
        requested = self.headers.get("Access-Control-Request-Headers") or ""
        if requested:
            known = {item.strip().lower() for item in allow_headers.split(",") if item.strip()}
            extra = [item.strip() for item in requested.split(",")
                     if item.strip() and item.strip().lower() not in known]
            if extra:
                allow_headers = allow_headers + ", " + ", ".join(extra)

        headers = {
            "Access-Control-Allow-Origin": allow_origin,
            "Access-Control-Allow-Methods": ALLOW_METHODS,
            "Access-Control-Allow-Headers": allow_headers,
            "Access-Control-Expose-Headers": "content-type, anthropic-version, request-id, x-request-id",
            "Access-Control-Max-Age": "86400",
            "Vary": "Origin",
        }
        # Private Network Access：預檢（帶 Access-Control-Request-Method）時要一併回應。
        if self.headers.get("Access-Control-Request-Method"):
            headers["Access-Control-Allow-Private-Network"] = "true"
        return headers

    def _send_json(self, status: int, payload: Dict, extra: Optional[Dict[str, str]] = None) -> int:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in self._cors_headers().items():
            self.send_header(key, value)
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)
        return len(body)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        for key, value in self._cors_headers().items():
            self.send_header(key, value)
        self.end_headers()

    def _client_ip(self) -> str:
        try:
            return self.client_address[0]
        except Exception:
            return ""

    def _ip_allowed(self) -> bool:
        allowlist = [ip for ip in self.options.ip_allowlist if ip]
        if not allowlist:
            return True
        return self._client_ip() in allowlist

    def _provided_token(self) -> str:
        token = (self.headers.get("x-api-key") or "").strip()
        if token:
            return token
        authorization = (self.headers.get("Authorization") or "").strip()
        if authorization.lower().startswith("bearer "):
            return authorization[7:].strip()
        return ""

    def _authorized(self) -> bool:
        if not self.options.require_token:
            return True
        expected = self.options.token or ""
        if not expected:
            return False
        return hmac.compare_digest(self._provided_token(), expected)

    def _read_body(self) -> bytes:
        encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in encoding:
            chunks = []
            while True:
                size_line = self.rfile.readline().strip()
                if not size_line:
                    break
                try:
                    size = int(size_line.split(b";")[0], 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return b""
        return self.rfile.read(length)

    # --- 路由 -------------------------------------------------------------
    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send_empty(204)

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        started = time.time()
        if not self._ip_allowed():
            self._send_json(403, {"type": "error", "error": {"type": "permission_error",
                                                              "message": "來源 IP 不在允許清單內。"}})
            return
        if path == "/health":
            body = {
                "ok": True,
                "service": "Claude Office Gateway",
                "started_at": getattr(self.server, "started_at", ""),
                "upstream_ready": self.options.upstream is not None,
                "allowed_origins": self.options.allowed_origins,
            }
            self._send_json(200, body)
            return
        if not self._authorized():
            self._send_json(401, {"type": "error", "error": {
                "type": "authentication_error",
                "message": "token 無效或缺少。請在 Office 外掛中填入本 App 顯示的 Gateway token。"}})
            self._record(LogEntry(method="GET", path=path, status=401,
                                  duration_ms=int((time.time() - started) * 1000),
                                  client_ip=self._client_ip(), error="token 無效"))
            return
        if path == "/v1/models":
            self._handle_models(path, started)
            return
        self._send_json(404, {"type": "error", "error": {
            "type": "not_found_error", "message": f"找不到路徑 {path}"}})
        self._record(LogEntry(method="GET", path=path, status=404,
                              duration_ms=int((time.time() - started) * 1000),
                              client_ip=self._client_ip(), error="路徑不存在"))

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        started = time.time()
        if not self._ip_allowed():
            self._send_json(403, {"type": "error", "error": {"type": "permission_error",
                                                              "message": "來源 IP 不在允許清單內。"}})
            return
        if not self._authorized():
            self._send_json(401, {"type": "error", "error": {
                "type": "authentication_error",
                "message": "token 無效或缺少。請在 Office 外掛中填入本 App 顯示的 Gateway token。"}})
            self._record(LogEntry(method="POST", path=path, status=401,
                                  duration_ms=int((time.time() - started) * 1000),
                                  client_ip=self._client_ip(), error="token 無效"))
            return
        if path == "/v1/messages":
            self._handle_messages(path, started)
            return
        self._send_json(404, {"type": "error", "error": {
            "type": "not_found_error", "message": f"找不到路徑 {path}"}})

    # --- 端點實作 ---------------------------------------------------------
    def _handle_models(self, path: str, started: float) -> None:
        model_ids = exposed_model_ids(self.options.model_aliases, self.options.fallback_model)
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        data = [
            {
                "id": model_id,
                "name": model_id,
                "type": "model",
                "display_name": model_id,
                "created_at": created,
            }
            for model_id in model_ids
        ]
        payload = {
            "data": data,
            "has_more": False,
            "first_id": model_ids[0] if model_ids else None,
            "last_id": model_ids[-1] if model_ids else None,
        }
        self._send_json(200, payload)
        self._record(LogEntry(method="GET", path=path, status=200,
                              duration_ms=int((time.time() - started) * 1000),
                              client_ip=self._client_ip()))

    def _handle_messages(self, path: str, started: float) -> None:
        raw = self._read_body()
        payload: Dict = {}
        if raw:
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"type": "error", "error": {
                    "type": "invalid_request_error", "message": "請求主體不是合法的 JSON。"}})
                self._record(LogEntry(method="POST", path=path, status=400,
                                      duration_ms=int((time.time() - started) * 1000),
                                      client_ip=self._client_ip(), error="JSON 解析失敗"))
                return

        requested_model = str(payload.get("model") or "")
        resolution = resolve_model(requested_model, self.options.model_aliases, self.options.fallback_model)
        payload["model"] = resolution.target

        upstream = self.options.upstream
        if upstream is None:
            self._send_json(503, {"type": "error", "error": {
                "type": "service_unavailable",
                "message": "尚未設定上游 API。請先在「API 設定」頁建立並啟用一組設定。"}})
            self._record(LogEntry(method="POST", path=path, status=503,
                                  duration_ms=int((time.time() - started) * 1000),
                                  client_ip=self._client_ip(), error="未設定上游"))
            return

        wants_stream = bool(payload.get("stream"))
        api_format = self.options.api_format
        upstream_path = "/v1/messages" if api_format == API_FORMAT_ANTHROPIC else "/v1/chat/completions"
        request_headers = self._build_upstream_headers(wants_stream)

        repairs: List[str] = []
        if api_format == API_FORMAT_OPENAI:
            try:
                openai_payload = anthropic_request_to_openai(payload)
            except ConversionError as exc:
                self._send_json(exc.status, {"type": "error", "error": {
                    "type": "not_implemented_error", "message": exc.message}})
                self._record(LogEntry(method="POST", path=path, status=exc.status,
                                      duration_ms=int((time.time() - started) * 1000),
                                      client_ip=self._client_ip(), error=exc.message))
                return
            body = json.dumps(openai_payload, ensure_ascii=False).encode("utf-8")
        else:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        try:
            response = upstream.open("POST", upstream_path, body, request_headers)
        except UpstreamError as exc:
            self._send_json(exc.status if exc.status >= 400 else 502, {"type": "error", "error": {
                "type": exc.kind, "message": exc.message}})
            self._record(LogEntry(method="POST", path=path, status=exc.status,
                                  duration_ms=int((time.time() - started) * 1000),
                                  client_ip=self._client_ip(),
                                  upstream=upstream.base_url, error=exc.message))
            return

        # MiniMax 等上游比 Anthropic 本體嚴格：工具缺 input_schema、
        # tool_use / tool_result 配對斷掉，會被整包拒絕（400 invalid params）。
        # 策略是「先照原樣送，只有上游明確抱怨才修一次並重試」，
        # 因此上游本來就接受的請求完全不會被更動。
        if api_format == API_FORMAT_ANTHROPIC:
            working = payload
            for _ in range(2):
                if response.status != 400:
                    break
                kind = detect_repair_kind(response.body.decode("utf-8", errors="replace"))
                if not kind:
                    break
                repaired, notes = repair_anthropic_payload(working, kinds=(kind,))
                if not notes:
                    break
                retry_body = json.dumps(repaired, ensure_ascii=False).encode("utf-8")
                try:
                    retry = upstream.open("POST", upstream_path, retry_body, request_headers)
                except UpstreamError:
                    break
                working = repaired
                body = retry_body
                response = retry
                repairs = repairs + notes + ["第一次上游回 400，已依上游訊息修正後重試"]

        if response.status >= 400:
            detail = response.body.decode("utf-8", errors="replace")
            # 附上一句話摘要：Office 外掛只會顯示 message，
            # 使用者要靠它才知道是「餘額不足」還是「金鑰錯了」。
            summary = short_status_hint(response.status, detail)
            self._send_json(response.status, {"type": "error", "error": {
                "type": "upstream_error",
                "message": f"上游回應 {response.status}：{summary}",
                "detail": detail[:2000]}})
            # 上游的原始回應一定要留下來：只有狀態碼時，400 看不出真正原因。
            self._record(LogEntry(method="POST", path=path, status=response.status,
                                  duration_ms=int((time.time() - started) * 1000),
                                  client_ip=self._client_ip(),
                                  upstream=upstream.base_url,
                                  request_bytes=len(body),
                                  response_bytes=len(response.body),
                                  error=f"上游 {response.status}：{detail[:300]}",
                                  note=self._request_note(requested_model, resolution.target, repairs)))
            return

        if response.is_stream:
            self._stream_response(response, path, started, requested_model, resolution, repairs)
        else:
            self._buffered_response(response, path, started, requested_model, resolution, repairs)

    def _build_upstream_headers(self, wants_stream: bool = False) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        for key, value in self.headers.items():
            if key.lower() in HOP_BY_HOP:
                continue
            headers[key] = value

        # 外掛帶來的認證標頭是「Gateway Token」，只屬於本機 Gateway，
        # 絕對不能轉送到上游服務（否則 Token 會出現在第三方的日誌裡）。
        # 上游的金鑰一律由這裡重新加上。
        headers.pop("Authorization", None)
        headers.pop("authorization", None)
        headers.pop("x-api-key", None)
        headers.pop("X-Api-Key", None)

        upstream = self.options.upstream
        api_key = upstream.api_key if upstream is not None else ""
        if self.options.api_format == API_FORMAT_OPENAI:
            # Anthropic 專屬標頭對 OpenAI 相容端沒有意義，部分伺服器會直接拒絕。
            headers.pop("anthropic-version", None)
            headers.pop("anthropic-beta", None)
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        else:
            headers.setdefault("anthropic-version", self.options.anthropic_version)
            if api_key:
                headers["x-api-key"] = api_key
        headers.setdefault("accept", "text/event-stream" if wants_stream else "application/json")
        return headers

    def _buffered_response(self, response, path: str, started: float,
                           requested_model: str, resolution,
                           repairs: Optional[List[str]] = None) -> None:
        body = response.body
        content_type = response.header("content-type", "application/json")
        if self.options.api_format == API_FORMAT_OPENAI:
            try:
                data = json.loads(body.decode("utf-8"))
                converted = openai_response_to_anthropic(data, resolution.target)
                body = json.dumps(converted, ensure_ascii=False).encode("utf-8")
                content_type = "application/json; charset=utf-8"
            except (UnicodeDecodeError, json.JSONDecodeError, ConversionError) as exc:
                self._send_json(502, {"type": "error", "error": {
                    "type": "conversion_error", "message": f"無法轉換上游回應：{exc}"}})
                self._record(LogEntry(method="POST", path=path, status=502,
                                      duration_ms=int((time.time() - started) * 1000),
                                      client_ip=self._client_ip(), error=f"轉換失敗：{exc}"))
                return
        self.send_response(response.status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in self._cors_headers().items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)
        self._record(LogEntry(method="POST", path=path, status=response.status,
                              duration_ms=int((time.time() - started) * 1000),
                              client_ip=self._client_ip(),
                              upstream=self.options.upstream.base_url if self.options.upstream else "",
                              request_bytes=0, response_bytes=len(body),
                              note=self._request_note(requested_model, resolution.target, repairs)))

    def _stream_response(self, response, path: str, started: float,
                         requested_model: str, resolution,
                         repairs: Optional[List[str]] = None) -> None:
        self.send_response(response.status)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        for key, value in self._cors_headers().items():
            self.send_header(key, value)
        self.end_headers()
        total = 0
        try:
            chunks = self.options.upstream.stream_chunks(response) if self.options.upstream else []
            if self.options.api_format == API_FORMAT_OPENAI:
                chunks = openai_stream_to_anthropic(chunks, resolution.target)
            for chunk in chunks:
                if not chunk:
                    continue
                self._write_chunk(chunk)
                total += len(chunk)
            self._write_chunk(b"")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except UpstreamError as exc:
            self._write_chunk(f"event: error\ndata: {json.dumps({'type': 'error', 'error': {'type': exc.kind, 'message': exc.message}})}\n\n".encode("utf-8"))
            self._write_chunk(b"")
        self._record(LogEntry(method="POST", path=path, status=response.status,
                              duration_ms=int((time.time() - started) * 1000),
                              client_ip=self._client_ip(),
                              upstream=self.options.upstream.base_url if self.options.upstream else "",
                              response_bytes=total, streaming=True,
                              note=self._request_note(requested_model, resolution.target, repairs)))

    def _write_chunk(self, data: bytes) -> None:
        self.wfile.write(b"%X\r\n" % len(data))
        if data:
            self.wfile.write(data)
        self.wfile.write(b"\r\n")
        self.wfile.flush()


class GatewayServer:
    """Gateway 的啟動／停止／狀態管理。"""

    def __init__(self, options: GatewayOptions, log_store: Optional[LogStore] = None) -> None:
        self.options = options
        self.log_store = log_store or LogStore()
        self._server: Optional[_GatewayHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._started_at = ""
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self._server is not None

    def info(self) -> GatewayRuntimeInfo:
        if self._server is None:
            return GatewayRuntimeInfo(running=False)
        return GatewayRuntimeInfo(
            running=True,
            address=self.options.host,
            port=self._server.server_address[1],
            scheme="https" if self.options.use_tls else "http",
            started_at=self._started_at,
        )

    def start(self) -> GatewayRuntimeInfo:
        with self._lock:
            if self._server is not None:
                raise GatewayError("Gateway 已在執行中。")
            if self.options.require_token and not self.options.token:
                raise GatewayError("尚未產生 Gateway token，無法啟動。")
            try:
                server = _GatewayHTTPServer((self.options.host, self.options.port), GatewayRequestHandler)
            except OSError as exc:
                if exc.errno == errno.EADDRINUSE:
                    raise GatewayError(
                        f"連接埠 {self.options.port} 已被其他程式占用。"
                        "請到「一般設定」更換連接埠，或停止占用該連接埠的程式。") from exc
                raise GatewayError(f"無法啟動 Gateway：{exc}") from exc
            server.options = self.options  # type: ignore[attr-defined]
            server.log_store = self.log_store  # type: ignore[attr-defined]
            if self.options.use_tls:
                if not self.options.cert_path or not self.options.key_path:
                    raise GatewayError("啟用 HTTPS 但找不到憑證或私鑰。")
                try:
                    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    context.load_cert_chain(self.options.cert_path, self.options.key_path)
                    server.socket = context.wrap_socket(server.socket, server_side=True)
                except (ssl.SSLError, OSError) as exc:
                    server.server_close()
                    raise GatewayError(f"TLS 憑證載入失敗：{exc}") from exc
            self._server = server
            self._started_at = time.strftime("%Y-%m-%d %H:%M:%S")
            self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                                            daemon=True, name="cog-gateway")
            self._thread.start()
            return self.info()

    def stop(self) -> None:
        with self._lock:
            server, thread = self._server, self._thread
            self._server = None
            self._thread = None
        if server is None:
            return
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)

    def __enter__(self) -> "GatewayServer":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()
