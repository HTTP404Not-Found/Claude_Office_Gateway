"""測試共用工具：假的上游、暫存資料夾、HTTP 客戶端。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from http.client import HTTPConnection, HTTPSConnection
from typing import Dict, Iterator, List, Optional, Tuple

from cog.upstream import UpstreamResponse


class FakeUpstream:
    """假的 UpstreamClient：記錄收到的請求，回傳設定好的回應。"""

    def __init__(self, status: int = 200, body: bytes = b'{"ok":true}',
                 headers: Optional[List[Tuple[str, str]]] = None,
                 stream_chunks: Optional[List[bytes]] = None,
                 api_key: str = "") -> None:
        self.base_url = "https://fake-upstream.test"
        self.api_key = api_key
        self.extra_headers: Dict[str, str] = {}
        self.status = status
        self.body = body
        self.headers = headers or [("content-type", "application/json")]
        self._stream_chunks = stream_chunks
        self.requests: List[Dict] = []

    def build_headers(self, headers: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        merged: Dict[str, str] = {}
        merged.update(headers or {})
        return merged

    def open(self, method: str, path: str, body: bytes = b"",
             headers: Optional[Dict[str, str]] = None) -> UpstreamResponse:
        self.requests.append({
            "method": method,
            "path": path,
            "body": body,
            "headers": dict(headers or {}),
        })
        response = UpstreamResponse(status=self.status, reason="OK",
                                    headers=list(self.headers), raw=None)
        if self._stream_chunks is not None:
            response.body = b""
        else:
            response.body = self.body
        return response

    def stream_chunks(self, response: UpstreamResponse, size: int = 65536) -> Iterator[bytes]:
        for chunk in (self._stream_chunks or []):
            yield chunk

    def close(self) -> None:
        pass


class ScriptedUpstream(FakeUpstream):
    """依序回傳不同回應的上游。

    用途：驗證「上游回 400 → Gateway 依上游訊息修正 → 重試一次」這條路徑。
    """

    def __init__(self, responses: List[Tuple[int, bytes]]) -> None:
        super().__init__()
        self._responses = list(responses)

    def open(self, method: str, path: str, body: bytes = b"",
             headers: Optional[Dict[str, str]] = None) -> UpstreamResponse:
        self.requests.append({
            "method": method,
            "path": path,
            "body": body,
            "headers": dict(headers or {}),
        })
        index = min(len(self.requests) - 1, len(self._responses) - 1)
        status, payload = self._responses[index]
        response = UpstreamResponse(status=status, reason="",
                                    headers=[("content-type", "application/json")], raw=None)
        response.body = payload
        return response


class TempHomeTestCase(unittest.TestCase):
    """把 App 的資料目錄指到暫存位置，避免污染真實設定。"""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="cog-test-")
        self._old_home = os.environ.get("CLAUDE_OFFICE_GATEWAY_HOME")
        os.environ["CLAUDE_OFFICE_GATEWAY_HOME"] = self._tmp

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("CLAUDE_OFFICE_GATEWAY_HOME", None)
        else:
            os.environ["CLAUDE_OFFICE_GATEWAY_HOME"] = self._old_home
        shutil.rmtree(self._tmp, ignore_errors=True)


def http_request(port: int, method: str, path: str, body: Optional[bytes] = None,
                 headers: Optional[Dict[str, str]] = None, tls: bool = False,
                 timeout: float = 10.0) -> Tuple[int, Dict[str, str], bytes]:
    """對本機 Gateway 送出一次請求，回傳 (status, headers, body)。"""
    conn = HTTPSConnection("127.0.0.1", port, timeout=timeout) if tls else \
        HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        hdrs = dict(headers or {})
        payload: Optional[bytes] = None
        if body is not None:
            payload = body.encode("utf-8") if isinstance(body, str) else bytes(body)
            hdrs.setdefault("Content-Length", str(len(payload)))
        conn.request(method, path, body=payload, headers=hdrs)
        raw = conn.getresponse()
        data = raw.read()
        return raw.status, {k.lower(): v for k, v in raw.getheaders()}, data
    finally:
        conn.close()


def json_body(payload: bytes) -> Dict:
    try:
        return json.loads(payload.decode("utf-8"))
    except Exception:
        return {}
