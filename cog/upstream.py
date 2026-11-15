"""上游（Anthropic 相容端點）客戶端。

使用 http.client 而非 urllib，以便精準控制串流：SSE 回應必須逐塊透傳，
任何緩衝都會讓 Office 外掛的串流功能卡住（官方文件明確記載此症狀）。
"""
from __future__ import annotations

import http.client
import json
import socket
import ssl
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

from .models import API_FORMAT_ANTHROPIC, API_FORMAT_OPENAI


class UpstreamError(Exception):
    """上游連線或回應錯誤。"""

    def __init__(self, message: str, status: int = 502, kind: str = "upstream_error") -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.kind = kind


@dataclass
class UpstreamResponse:
    status: int = 0
    reason: str = ""
    headers: List[Tuple[str, str]] = field(default_factory=list)
    body: bytes = b""
    raw: Optional[http.client.HTTPResponse] = None
    # 送出這次請求時使用的逾時秒數（stream_chunks 是 staticmethod，
    # 只能從回應物件取得，才不會出現 self 未定義的錯誤）。
    timeout: float = 0.0

    @property
    def is_stream(self) -> bool:
        for key, value in self.headers:
            if key.lower() == "content-type":
                return "text/event-stream" in value.lower()
        return False

    def header(self, name: str, default: str = "") -> str:
        for key, value in self.headers:
            if key.lower() == name.lower():
                return value
        return default

    def json(self) -> Dict:
        if not self.body:
            return {}
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}


def join_url(base_url: str, path: str) -> str:
    """把 base URL 與路徑接合，避免出現 /v1/v1/messages 這類重複。"""
    base = (base_url or "").strip().rstrip("/")
    suffix = path if path.startswith("/") else "/" + path
    if base.endswith("/v1") and suffix.startswith("/v1/"):
        suffix = suffix[3:]
    return base + suffix


class UpstreamClient:
    """單一上游端點的客戶端。"""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        timeout: float = 120.0,
        verify_tls: bool = True,
        extra_headers: Optional[Dict[str, str]] = None,
        api_format: str = API_FORMAT_ANTHROPIC,
    ) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.api_key = api_key or ""
        self.timeout = float(timeout) if timeout and timeout > 0 else 120.0
        self.verify_tls = verify_tls
        self.extra_headers = dict(extra_headers or {})
        self.api_format = api_format
        self._parsed = urlsplit(self.base_url)
        if self._parsed.scheme not in ("http", "https"):
            raise UpstreamError(f"不支援的 Base URL 協定：{self._parsed.scheme}", kind="bad_base_url")
        if not self._parsed.hostname:
            raise UpstreamError("Base URL 缺少主機名稱。", kind="bad_base_url")

    # --- 連線 -------------------------------------------------------------
    def _context(self) -> Optional[ssl.SSLContext]:
        if self._parsed.scheme != "https":
            return None
        context = ssl.create_default_context()
        if not self.verify_tls:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return context

    def _connect(self) -> http.client.HTTPConnection:
        host = self._parsed.hostname or ""
        port = self._parsed.port or (443 if self._parsed.scheme == "https" else 80)
        if self._parsed.scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self._context())
        return http.client.HTTPConnection(host, port, timeout=self.timeout)

    def build_headers(self, headers: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        merged: Dict[str, str] = {}
        merged.update(self.extra_headers)
        merged.update(headers or {})
        return merged

    def open(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        headers: Optional[Dict[str, str]] = None,
    ) -> UpstreamResponse:
        """送出請求並回傳原始回應（串流時 body 為空，改用 raw 讀取）。"""
        target = join_url(self.base_url, path)
        parts = urlsplit(target)
        request_path = parts.path or "/"
        if parts.query:
            request_path += "?" + parts.query
        conn = self._connect()
        try:
            try:
                conn.request(method, request_path, body=body or None,
                             headers=self.build_headers(headers))
                raw = conn.getresponse()
            except ssl.SSLCertVerificationError as exc:
                raise UpstreamError(f"TLS 憑證驗證失敗：{exc}", kind="tls_error") from exc
            except ssl.SSLError as exc:
                raise UpstreamError(f"TLS 連線錯誤：{exc}", kind="tls_error") from exc
            except socket.timeout as exc:
                raise UpstreamError(f"連線逾時（{self.timeout:.0f} 秒）。", kind="timeout") from exc
            except socket.gaierror as exc:
                raise UpstreamError(f"無法解析主機名稱：{exc}", kind="dns_error") from exc
            except ConnectionRefusedError as exc:
                raise UpstreamError("上游拒絕連線（服務可能沒有啟動）。",
                                    kind="connection_refused") from exc
            except OSError as exc:
                raise UpstreamError(f"網路錯誤：{exc}", kind="network_error") from exc
        except BaseException:
            # 失敗時一定要關掉連線，否則逾時／斷線會累積成 socket 外洩。
            conn.close()
            raise

        response = UpstreamResponse(
            status=raw.status,
            reason=raw.reason or "",
            headers=list(raw.getheaders()),
            raw=raw,
            timeout=self.timeout,
        )
        content_type = response.header("content-type", "")
        if "text/event-stream" not in content_type.lower():
            try:
                response.body = raw.read()
            except socket.timeout as exc:
                conn.close()
                raise UpstreamError(f"讀取回應逾時（{self.timeout:.0f} 秒）。",
                                    kind="timeout") from exc
            except OSError as exc:
                conn.close()
                raise UpstreamError(f"讀取回應失敗：{exc}", kind="network_error") from exc
            # 非串流的回應已完整讀出，連線可以立刻釋放。
            conn.close()
        return response

    def close(self) -> None:
        pass

    # --- 便利方法 ---------------------------------------------------------
    def request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> UpstreamResponse:
        body = b""
        merged = dict(headers or {})
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            merged.setdefault("content-type", "application/json")
        merged.setdefault("accept", "application/json")
        return self.open(method, path, body, merged)

    @staticmethod
    def stream_chunks(response: UpstreamResponse, size: int = 65536) -> Iterator[bytes]:
        """逐塊讀取串流回應（read1 不會等到湊滿緩衝區）。"""
        raw = response.raw
        if raw is None:
            if response.body:
                yield response.body
            return
        try:
            while True:
                chunk = raw.read1(size) if hasattr(raw, "read1") else raw.read(size)
                if not chunk:
                    break
                yield chunk
        except socket.timeout as exc:
            raise UpstreamError(f"串流讀取逾時（{response.timeout:.0f} 秒）。",
                                kind="timeout") from exc
        except OSError as exc:
            raise UpstreamError(f"串流中斷：{exc}", kind="network_error") from exc
        finally:
            # 串流結束（含中途斷線）都要釋放上游連線。
            try:
                raw.close()
            except Exception:  # pragma: no cover - 關閉失敗不影響已送出的內容
                pass
