"""資料模型：API 設定、應用設定、Gateway 設定。

設計原則：任何會被序列化成 JSON 的物件都 **不含** 金鑰或 token；
機密一律以「Keychain 帳號名」的形式引用，由 keychain 模組在執行期取出。
"""
from __future__ import annotations

import dataclasses
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# --- API 相容格式 ---------------------------------------------------------------
# anthropic : Anthropic Messages API（MiniMax / Anthropic / LiteLLM 等）。直通。
# openai    : OpenAI Chat Completions 格式。需要協定轉換（有限支援，見 converter.py）。
API_FORMAT_ANTHROPIC = "anthropic"
API_FORMAT_OPENAI = "openai"
SUPPORTED_API_FORMATS = (API_FORMAT_ANTHROPIC, API_FORMAT_OPENAI)

API_FORMAT_LABELS = {
    API_FORMAT_ANTHROPIC: "Anthropic Messages（anthropic）",
    API_FORMAT_OPENAI: "OpenAI Chat Completions（openai）",
}

# --- 上游連線模式 ---------------------------------------------------------------
# direct     : Gateway 直接連到設定中的 Base URL（MiniMax 等）。
# local_proxy: Gateway 連到本機既有的第三方代理（例如 CC Switch 的本機路由服務）。
UPSTREAM_DIRECT = "direct"
UPSTREAM_LOCAL_PROXY = "local_proxy"

# --- 監聽模式 -------------------------------------------------------------------
BIND_LOOPBACK = "loopback"
BIND_LAN = "lan"

# --- 憑證信任範圍 ---------------------------------------------------------------
TRUST_USER = "user"
TRUST_SYSTEM = "system"


@dataclass
class EndpointProfile:
    """一組 API 服務設定（金鑰不在此物件內）。"""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    name: str = ""
    provider: str = ""
    api_format: str = API_FORMAT_ANTHROPIC
    base_url: str = ""
    model_id: str = ""
    timeout: float = 120.0
    key_account: str = ""
    extra_headers: Dict[str, str] = field(default_factory=dict)
    notes: str = ""
    created_at: str = ""

    def __post_init__(self) -> None:
        if not self.key_account:
            self.key_account = f"profile:{self.id}"
        if self.api_format not in SUPPORTED_API_FORMATS:
            raise ValueError(f"不支援的 API 相容格式：{self.api_format}")
        if self.timeout <= 0:
            raise ValueError("逾時時間必須大於 0 秒")

    @property
    def display_name(self) -> str:
        return self.name or self.provider or self.base_url or self.id

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EndpointProfile":
        allowed = {f.name for f in dataclasses.fields(cls)}
        payload = {k: v for k, v in (data or {}).items() if k in allowed}
        try:
            return cls(**payload)
        except (TypeError, ValueError):
            # 設定檔內容損毀時退回可用的預設值，而不是讓整個 App 起不來。
            # 但必須明確標示「這一組已損毀」，否則使用者會誤以為它還能用，
            # 實際上格式已被悄悄改掉、請求會送到錯誤的上游。
            original_name = str(payload.get("name") or "").strip()
            damaged = "（設定已損毀，請重新填寫）"
            payload["id"] = payload.get("id") or uuid.uuid4().hex[:12]
            payload["name"] = f"{damaged}{original_name}" if original_name else damaged
            payload["timeout"] = 120.0
            payload["api_format"] = API_FORMAT_ANTHROPIC
            payload["base_url"] = ""
            payload["model_id"] = ""
            payload["notes"] = "此設定無法解析，已重置為預設值；請確認 Base URL、模型與 API 格式後重新填寫。"
            return cls(**{k: v for k, v in payload.items() if k in allowed})


@dataclass
class AppSettings:
    """一般設定（不含機密）。"""

    port: int = 8443
    use_tls: bool = True
    # Office 外掛的 WebView 封鎖 loopback，預設必須監聽區域網路。
    bind_mode: str = BIND_LAN
    allowed_origins: List[str] = field(default_factory=lambda: ["https://pivot.claude.ai"])
    # 可連入 Gateway 的客戶端 IP；空清單代表不限制（同網段皆可，但仍需 Gateway Token）。
    ip_allowlist: List[str] = field(default_factory=list)
    upstream_mode: str = UPSTREAM_DIRECT
    local_proxy_base_url: str = ""
    request_timeout: float = 120.0
    verify_upstream_tls: bool = True
    log_request_bodies: bool = False
    max_log_entries: int = 500
    active_profile_id: str = ""
    model_aliases: Dict[str, str] = field(default_factory=dict)
    trust_scope: str = TRUST_SYSTEM
    auto_start_gateway: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppSettings":
        allowed = {f.name for f in dataclasses.fields(cls)}
        payload = {k: v for k, v in (data or {}).items() if k in allowed}
        settings = cls()
        for key, value in payload.items():
            setattr(settings, key, value)
        if settings.bind_mode not in (BIND_LOOPBACK, BIND_LAN):
            settings.bind_mode = BIND_LAN
        if settings.upstream_mode not in (UPSTREAM_DIRECT, UPSTREAM_LOCAL_PROXY):
            settings.upstream_mode = UPSTREAM_DIRECT
        if settings.trust_scope not in (TRUST_USER, TRUST_SYSTEM):
            settings.trust_scope = TRUST_SYSTEM
        if not settings.allowed_origins:
            settings.allowed_origins = ["https://pivot.claude.ai"]
        allowlist = settings.ip_allowlist
        if isinstance(allowlist, str):
            allowlist = [part for part in allowlist.replace(";", ",").split(",")]
        settings.ip_allowlist = [str(part).strip() for part in (allowlist or []) if str(part).strip()]
        try:
            settings.port = int(settings.port)
        except (TypeError, ValueError):
            settings.port = 8443
        settings.port = max(1, min(65535, settings.port))
        try:
            settings.request_timeout = float(settings.request_timeout)
        except (TypeError, ValueError):
            settings.request_timeout = 120.0
        if settings.request_timeout <= 0:
            settings.request_timeout = 120.0
        try:
            settings.max_log_entries = max(50, min(5000, int(settings.max_log_entries)))
        except (TypeError, ValueError):
            settings.max_log_entries = 500
        return settings

    @property
    def bind_address(self) -> str:
        return "127.0.0.1" if self.bind_mode == BIND_LOOPBACK else "0.0.0.0"


@dataclass
class GatewayRuntimeInfo:
    """Gateway 執行狀態（唯讀快照）。"""

    running: bool = False
    address: str = ""
    port: int = 0
    scheme: str = "https"
    started_at: str = ""
    error: str = ""

    @property
    def base_url(self) -> str:
        if not self.running:
            return ""
        host = self.address
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        if ":" in host:
            host = f"[{host}]"
        return f"{self.scheme}://{host}:{self.port}"
