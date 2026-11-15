"""連線測試與錯誤分類。

每個測試結果都附帶「可行的修正提示」，讓使用者知道下一步該做什麼，
而不是只看到一段錯誤訊息。
"""
from __future__ import annotations

import http.client
import json
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .hints import body_mentions as _body_mentions
from .hints import upstream_status_hint as _status_hint
from .models import API_FORMAT_ANTHROPIC, API_FORMAT_OPENAI, EndpointProfile
from .upstream import UpstreamClient, UpstreamError, join_url

ORIGIN = "https://pivot.claude.ai"


@dataclass
class TestResult:
    name: str = ""
    ok: bool = False
    detail: str = ""
    hint: str = ""
    elapsed_ms: int = 0
    extra: Dict[str, str] = field(default_factory=dict)

    @property
    def status_text(self) -> str:
        return "通過" if self.ok else "失敗"


def classify_upstream_error(exc: UpstreamError, region_hint: bool = True) -> str:
    """把上游錯誤轉成可操作的修正提示。"""
    kind = exc.kind
    if kind == "timeout":
        return "連線逾時。請在「API 設定」把逾時時間調大（例如 180 秒），或確認網路／防火牆。"
    if kind == "dns_error":
        return "無法解析主機名稱。請確認 Base URL 是否正確、網路是否連線。"
    if kind == "connection_refused":
        return "上游拒絕連線。若使用本機代理模式，請確認該代理服務已啟動。"
    if kind == "tls_error":
        return "TLS 憑證驗證失敗。可在「一般設定」關閉「驗證上游憑證」，但建議先檢查 Base URL。"
    if kind == "bad_base_url":
        return "Base URL 格式不正確。請填完整的 base URL，例如 https://api.minimaxi.com/anthropic。"
    if kind == "network_error":
        return "網路錯誤。請檢查網路連線與防火牆設定。"
    return "請確認 Base URL 與 API Key 正確，且金鑰與伺服器區域相符。"


def extract_text(content: Any) -> Tuple[str, List[str]]:
    """從 Anthropic 格式的回應取出文字，並回傳各內容區塊的類型。

    需要型別清單是因為推理型模型（例如 MiniMax-M3）在 max_tokens 很小時
    只會回 thinking 區塊、沒有文字；只顯示「（空）」使用者會無從判斷原因。
    """
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, ["text"]
    if not isinstance(content, list):
        return "", []
    parts: List[str] = []
    kinds: List[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
            kinds.append("text")
            continue
        if not isinstance(block, dict):
            continue
        kind = str(block.get("type") or "unknown")
        kinds.append(kind)
        if kind == "text" or (kind == "unknown" and "text" in block):
            parts.append(str(block.get("text") or ""))
    return "\n".join(parts), kinds


def _ssl_context(ca_file: Optional[str]) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if ca_file:
        try:
            context.load_verify_locations(cafile=ca_file)
        except OSError:
            pass
    return context


def _http_request(
    url: str,
    method: str = "GET",
    body: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 30.0,
    ca_file: Optional[str] = None,
) -> Tuple[int, Dict[str, str], bytes]:
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=_ssl_context(ca_file))
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        payload = response.read()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, payload
    finally:
        conn.close()


def test_upstream(profile: EndpointProfile, api_key: str, timeout: float = 30.0) -> List[TestResult]:
    """測試上游 API：模型清單 + 一次最小對話。"""
    results: List[TestResult] = []
    if not profile.base_url:
        results.append(TestResult(name="檢查設定", ok=False, detail="尚未填寫 Base URL。",
                                  hint="請在「API 設定」填入上游的 base URL。"))
        return results
    if not api_key:
        results.append(TestResult(name="檢查金鑰", ok=False, detail="尚未設定 API Key。",
                                  hint="請在「API 設定」輸入 API Key（會存入 macOS Keychain）。"))
        return results

    client = UpstreamClient(
        profile.base_url, api_key=api_key, timeout=timeout,
        verify_tls=True, api_format=profile.api_format,
    )

    # 1) 模型清單
    started = time.time()
    try:
        response = client.request_json("GET", "/v1/models", headers={"x-api-key": api_key})
        elapsed = int((time.time() - started) * 1000)
        if response.status == 200:
            data = response.json()
            models = data.get("data") if isinstance(data, dict) else None
            count = len(models) if isinstance(models, list) else 0
            ids = [str(item.get("id")) for item in (models or [])
                   if isinstance(item, dict) and item.get("id")]
            detail = f"上游回應 200，列出 {count} 個模型。"
            if ids:
                shown = "、".join(ids[:12])
                detail += f"可用的模型 ID：{shown}" + ("…" if len(ids) > 12 else "")
            results.append(TestResult(
                name="取得模型清單（GET /v1/models）", ok=True,
                detail=detail, elapsed_ms=elapsed,
                hint="請把上面的模型 ID 填到「API 設定」的「模型 ID」欄位。" if ids else ""))
        elif response.status in (401, 403):
            results.append(TestResult(
                name="取得模型清單（GET /v1/models）", ok=False,
                detail=f"上游回應 {response.status}。", elapsed_ms=elapsed,
                hint=_status_hint(response.status, response.body.decode("utf-8", "replace"))))
        elif response.status == 404:
            results.append(TestResult(
                name="取得模型清單（GET /v1/models）", ok=False,
                detail="上游回應 404（此服務可能不提供模型清單）。", elapsed_ms=elapsed,
                hint="部分相容服務不實作 /v1/models。只要訊息端點可用，仍可正常運作。"))
        else:
            results.append(TestResult(
                name="取得模型清單（GET /v1/models）", ok=False,
                detail=f"上游回應 {response.status}。", elapsed_ms=elapsed,
                hint=_status_hint(response.status)))
    except UpstreamError as exc:
        results.append(TestResult(
            name="取得模型清單（GET /v1/models）", ok=False,
            detail=exc.message, elapsed_ms=int((time.time() - started) * 1000),
            hint=classify_upstream_error(exc)))

    # 2) 最小訊息請求
    started = time.time()
    model = profile.model_id or "claude-sonnet-4-6"
    try:
        if profile.api_format == API_FORMAT_OPENAI:
            payload = {"model": model, "max_tokens": 64, "messages": [{"role": "user", "content": "ping"}]}
            path = "/v1/chat/completions"
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        else:
            payload = {"model": model, "max_tokens": 64,
                       "messages": [{"role": "user", "content": "ping"}]}
            path = "/v1/messages"
            headers = {"x-api-key": api_key, "Content-Type": "application/json",
                       "anthropic-version": "2023-06-01"}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        response = client.request_json("POST", path, payload, headers)
        elapsed = int((time.time() - started) * 1000)
        if response.status == 200:
            results.append(TestResult(
                name="送出測試訊息（POST /v1/messages）", ok=True,
                detail="上游回應 200，回應格式正常。", elapsed_ms=elapsed))
        else:
            results.append(TestResult(
                name="送出測試訊息（POST /v1/messages）", ok=False,
                detail=f"上游回應 {response.status}：{response.body.decode('utf-8', 'replace')[:300]}",
                elapsed_ms=elapsed,
                hint=_status_hint(response.status, response.body.decode("utf-8", "replace"))))
    except UpstreamError as exc:
        results.append(TestResult(
            name="送出測試訊息（POST /v1/messages）", ok=False,
            detail=exc.message, elapsed_ms=int((time.time() - started) * 1000),
            hint=classify_upstream_error(exc)))
    return results


def test_gateway(
    base_url: str,
    token: str,
    ca_file: Optional[str] = None,
    timeout: float = 30.0,
) -> List[TestResult]:
    """模擬 Office 外掛對 Gateway 的實際行為：預檢、模型清單、訊息、串流。"""
    results: List[TestResult] = []
    if not base_url:
        results.append(TestResult(name="Gateway 檢查", ok=False, detail="Gateway 尚未啟動。",
                                  hint="請先啟動 Gateway。"))
        return results
    base = base_url.rstrip("/")
    auth_headers = {"x-api-key": token, "Content-Type": "application/json",
                    "anthropic-version": "2023-06-01", "Origin": ORIGIN}

    # 1) 預檢
    # 刻意完全模仿瀏覽器（Office 外掛的 WebView）實際會送出的預檢：
    # 含 Private Network Access 標頭，以及 Anthropic SDK 會帶的自訂標頭。
    requested_headers = ("x-api-key, anthropic-version, anthropic-beta, content-type, "
                         "authorization, anthropic-dangerous-direct-browser-access, "
                         "x-stainless-lang, x-stainless-package-version")
    started = time.time()
    try:
        status, headers, _ = _http_request(
            base + "/v1/messages", method="OPTIONS",
            headers={
                "Origin": ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": requested_headers,
                "Access-Control-Request-Private-Network": "true",
            },
            timeout=timeout, ca_file=ca_file,
        )
        elapsed = int((time.time() - started) * 1000)
        allow_origin = headers.get("access-control-allow-origin", "")
        allow_headers = headers.get("access-control-allow-headers", "").lower()
        allow_private = headers.get("access-control-allow-private-network", "")
        problems = []
        if status not in (200, 204):
            problems.append(f"預檢回應 {status}")
        if allow_origin not in (ORIGIN, "*"):
            problems.append(f"Access-Control-Allow-Origin 為 {allow_origin or '（缺少）'}")
        for required in ("x-api-key", "anthropic-version", "content-type"):
            if required not in allow_headers:
                problems.append(f"預檢未列出 {required}")
        # 瀏覽器要求的每一個標頭都必須被允許，少一個就會整個被擋掉。
        for required in [item.strip().lower() for item in requested_headers.split(",") if item.strip()]:
            if required not in allow_headers:
                problems.append(f"預檢未允許 {required}")
        if allow_private.lower() != "true":
            problems.append("預檢缺少 Access-Control-Allow-Private-Network（瀏覽器會擋掉本機／區網位址）")
        if problems:
            results.append(TestResult(
                name="CORS 預檢（OPTIONS /v1/messages）", ok=False,
                detail="；".join(problems), elapsed_ms=elapsed,
                hint="預檢未通過，Office 外plug 會直接顯示「Connection error／Load failed」。"))
        else:
            results.append(TestResult(
                name="CORS 預檢（OPTIONS /v1/messages）", ok=True,
                detail=f"預檢通過（{status}），CORS 標頭齊全。", elapsed_ms=elapsed))
    except Exception as exc:
        results.append(TestResult(
            name="CORS 預檢（OPTIONS /v1/messages）", ok=False, detail=str(exc),
            elapsed_ms=int((time.time() - started) * 1000),
            hint="無法連線到 Gateway。請確認服務是否啟動、連接埠是否正確、憑證是否受信任。"))

    # 2) 模型清單
    started = time.time()
    try:
        status, headers, body = _http_request(base + "/v1/models", headers=auth_headers,
                                               timeout=timeout, ca_file=ca_file)
        elapsed = int((time.time() - started) * 1000)
        if status == 200:
            data = json.loads(body.decode("utf-8"))
            ids = [item.get("id") for item in data.get("data", [])]
            results.append(TestResult(
                name="模型清單（GET /v1/models）", ok=True,
                detail=f"回應 200，提供 {len(ids)} 個模型：{'、'.join(ids) if ids else '（無）'}",
                elapsed_ms=elapsed))
        elif status == 401:
            results.append(TestResult(
                name="模型清單（GET /v1/models）", ok=False, detail="回應 401。", elapsed_ms=elapsed,
                hint="Gateway token 不符。請確認外掛中貼的是本 App 顯示的 token。"))
        else:
            results.append(TestResult(
                name="模型清單（GET /v1/models）", ok=False, detail=f"回應 {status}。", elapsed_ms=elapsed,
                hint=_status_hint(status)))
    except Exception as exc:
        results.append(TestResult(
            name="模型清單（GET /v1/models）", ok=False, detail=str(exc),
            elapsed_ms=int((time.time() - started) * 1000), hint="無法連線到 Gateway。"))

    # 3) 非串流訊息
    started = time.time()
    try:
        payload = json.dumps({
            "model": "claude-sonnet-4-6", "max_tokens": 64,
            "messages": [{"role": "user", "content": "ping"}],
        }).encode("utf-8")
        status, headers, body = _http_request(base + "/v1/messages", method="POST", body=payload,
                                               headers=auth_headers, timeout=timeout, ca_file=ca_file)
        elapsed = int((time.time() - started) * 1000)
        if status == 200:
            data = json.loads(body.decode("utf-8"))
            text, kinds = extract_text(data.get("content") if isinstance(data, dict) else None)
            detail = f"回應 200。內容：{text.strip()[:120] or '（空）'}"
            if not text.strip() and kinds:
                detail += f"（收到 {len(kinds)} 個內容區塊：{'、'.join(kinds)}，但沒有文字內容）"
            results.append(TestResult(
                name="非串流訊息（POST /v1/messages）", ok=True,
                detail=detail, elapsed_ms=elapsed))
        else:
            results.append(TestResult(
                name="非串流訊息（POST /v1/messages）", ok=False,
                detail=f"回應 {status}：{body.decode('utf-8', 'replace')[:300]}", elapsed_ms=elapsed,
                hint=_status_hint(status, body.decode("utf-8", "replace"))))
    except Exception as exc:
        results.append(TestResult(
            name="非串流訊息（POST /v1/messages）", ok=False, detail=str(exc),
            elapsed_ms=int((time.time() - started) * 1000), hint="無法連線到 Gateway。"))

    # 4) 串流訊息
    started = time.time()
    try:
        payload = json.dumps({
            "model": "claude-sonnet-4-6", "max_tokens": 64, "stream": True,
            "messages": [{"role": "user", "content": "ping"}],
        }).encode("utf-8")
        parts = urlsplit(base)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if parts.scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=_ssl_context(ca_file))
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("POST", parts.path + "/v1/messages", body=payload, headers=auth_headers)
        response = conn.getresponse()
        events = []
        while True:
            line = response.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").strip()
            if text.startswith("event:"):
                events.append(text[6:].strip())
            if len(events) >= 12:
                break
        conn.close()
        elapsed = int((time.time() - started) * 1000)
        if response.status == 200 and events:
            results.append(TestResult(
                name="串流訊息（SSE）", ok=True,
                detail=f"收到事件：{'、'.join(events[:6])}", elapsed_ms=elapsed))
        elif response.status == 200:
            results.append(TestResult(
                name="串流訊息（SSE）", ok=False,
                detail="回應 200 但沒有收到任何 SSE 事件。", elapsed_ms=elapsed,
                hint="串流未透傳。請確認上游支援 SSE，且沒有在中間層被緩衝。"))
        else:
            results.append(TestResult(
                name="串流訊息（SSE）", ok=False, detail=f"回應 {response.status}。", elapsed_ms=elapsed,
                hint=_status_hint(response.status)))
    except Exception as exc:
        results.append(TestResult(
            name="串流訊息（SSE）", ok=False, detail=str(exc),
            elapsed_ms=int((time.time() - started) * 1000), hint="無法連線到 Gateway 或串流被中斷。"))

    return results
