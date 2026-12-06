"""應用服務層：協調設定、金鑰、憑證與 Gateway 生命週期。

UI 只跟這個類別互動，不直接碰 Keychain / 檔案 / socket，
因此核心邏輯可以獨立測試。
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .certs import CertificateInfo, certificate_info, verify_trust
from .diagnostics import LogStore
from .gateway import GatewayError, GatewayOptions, GatewayServer
from .keychain import get_secret, set_secret
from .mapping import DEFAULT_ALIASES
from .models import (
    API_FORMAT_ANTHROPIC,
    BIND_LAN,
    TRUST_SYSTEM,
    TRUST_USER,
    AppSettings,
    EndpointProfile,
    GatewayRuntimeInfo,
)
from .netinfo import primary_lan_ipv4
from .portability import (
    cert_covered_ips,
    ensure_certificate,
    ensure_install_record,
    import_settings,
    plan_migration,
)
from .store import ProfileStore, SettingsStore
from .upstream import UpstreamClient

log = logging.getLogger(__name__)

TOKEN_ACCOUNT = "gateway-token"


class GatewayService:
    """App 的核心協調者。"""

    def __init__(self, settings_store: Optional[SettingsStore] = None,
                 profile_store: Optional[ProfileStore] = None,
                 log_store: Optional[LogStore] = None) -> None:
        self.settings_store = settings_store or SettingsStore()
        self.profile_store = profile_store or ProfileStore()
        self.log_store = log_store or LogStore()
        self.settings: AppSettings = self.settings_store.load()
        self.log_store.set_max(self.settings.max_log_entries)
        self._server: Optional[GatewayServer] = None
        self._lock = threading.Lock()

    # --- 跨機器搬移 --------------------------------------------------------
    def install_record(self) -> Dict:
        """本機安裝紀錄（含機器指紋）。"""
        return ensure_install_record()

    def plan_migration(self, export_path: str) -> Dict:
        """預覽從其他 Mac 搬移設定會發生什麼事（尚未套用）。"""
        payload = import_settings(Path(export_path))
        return plan_migration(payload, [p.id for p in self.profiles()])

    def apply_migration(self, export_path: str) -> Dict:
        """把另一台 Mac 匯出的設定套用到本機。

        會做三件事：
          1. 匯入 API 設定清單（不含金鑰，金鑰需重新輸入）
          2. 沿用一般設定（連接埠、監聽模式、來源限制、模型對照等）
          3. 重新產生自簽憑證 —— 舊憑證的 SAN 綁定舊機器的區網 IP，在新機一定不適用
        """
        payload = import_settings(Path(export_path))
        profiles = (payload.get("profiles") or {}).get("profiles") or []
        imported = 0
        for item in profiles:
            try:
                self.profile_store.save(EndpointProfile.from_dict(item))
                imported += 1
            except Exception as exc:
                log.warning("搬移設定失敗（%s）：%s", item.get("id", "?"), exc)

        settings_payload = payload.get("settings") or {}
        merged = 0
        if settings_payload:
            current = self.settings
            for key in ("port", "use_tls", "bind_mode", "allowed_origins", "ip_allowlist",
                        "upstream_mode", "local_proxy_base_url", "request_timeout",
                        "verify_upstream_tls", "max_log_entries", "model_aliases",
                        "trust_scope"):
                if key in settings_payload:
                    setattr(current, key, settings_payload[key])
            self.save_settings(AppSettings.from_dict(current.to_dict()))  # 重新正規化
            merged = 1

        cert_regenerated = False
        cert_note = ""
        if self.settings.use_tls:
            try:
                info, cert_regenerated = ensure_certificate()
                # openssl 輸出的 SAN 條目是「IP Address:1.2.3.4」，
                # 只比對 "IP:" 會永遠是空清單，所以統一走 cert_covered_ips()。
                covered = cert_covered_ips(info.cert_path)
                cert_note = ("憑證已重新產生，SAN 涵蓋 " + "、".join(covered)) if covered else "憑證已重新產生。"
            except Exception as exc:
                cert_note = f"憑證重新產生失敗：{exc}"

        report = plan_migration(payload, [])
        report.update({
            "imported_profiles": imported,
            "merged_settings": merged,
            "certificate_regenerated": cert_regenerated,
            "certificate_note": cert_note,
            "needs_key_profiles": [p.display_name for p in self.profiles()],
        })
        return report

    # --- 設定 -------------------------------------------------------------
    def reload(self) -> AppSettings:
        self.settings = self.settings_store.load()
        self.log_store.set_max(self.settings.max_log_entries)
        return self.settings

    def save_settings(self, settings: AppSettings) -> None:
        self.settings = settings
        self.settings_store.save(settings)
        self.log_store.set_max(settings.max_log_entries)

    def profiles(self) -> List[EndpointProfile]:
        return self.profile_store.list()

    def active_profile(self) -> Optional[EndpointProfile]:
        profiles = self.profiles()
        if not profiles:
            return None
        for profile in profiles:
            if profile.id == self.settings.active_profile_id:
                return profile
        return profiles[0]

    def api_key_for(self, profile: EndpointProfile) -> str:
        try:
            return get_secret(profile.key_account) or ""
        except Exception as exc:
            log.warning("讀取金鑰失敗：%s", exc)
            return ""

    # --- Gateway token ----------------------------------------------------
    def ensure_token(self, regenerate: bool = False) -> str:
        if not regenerate:
            existing = ""
            try:
                existing = get_secret(TOKEN_ACCOUNT) or ""
            except Exception:
                existing = ""
            if existing:
                return existing
        token = secrets.token_hex(24)
        set_secret(TOKEN_ACCOUNT, token)
        return token

    def current_token(self) -> str:
        try:
            return get_secret(TOKEN_ACCOUNT) or ""
        except Exception:
            return ""

    # --- 憑證 -------------------------------------------------------------
    def ensure_certificate(self, regenerate: bool = False) -> Tuple[CertificateInfo, bool]:
        return ensure_certificate(regenerate=regenerate)

    def certificate_status(self) -> Tuple[bool, str]:
        info = certificate_info(self._cert_path())
        if not info.exists:
            return False, "尚未產生憑證。"
        trusted, message = verify_trust(info.cert_path)
        return trusted, message

    def _cert_path(self) -> str:
        from .paths import certs_dir
        return str(certs_dir() / "gateway-cert.pem")

    def _key_path(self) -> str:
        from .paths import certs_dir
        return str(certs_dir() / "gateway-key.pem")

    # --- 對外網址 ---------------------------------------------------------
    def gateway_url(self) -> str:
        """顯示給使用者、要在 Office 外貼的 Gateway URL。"""
        settings = self.settings
        scheme = "https" if settings.use_tls else "http"
        if settings.bind_mode == BIND_LAN:
            host = primary_lan_ipv4() or "127.0.0.1"
        else:
            host = "127.0.0.1"
        return f"{scheme}://{host}:{settings.port}"

    def effective_aliases(self, profile: Optional[EndpointProfile]) -> Dict[str, str]:
        """目前實際生效的模型對照表。"""
        aliases = dict(self.settings.model_aliases or {})
        if aliases:
            fallback = profile.model_id if profile else ""
            return {name: (target or fallback) for name, target in aliases.items()}
        fallback = profile.model_id if profile else ""
        return {name: fallback for name in DEFAULT_ALIASES}

    def _build_upstream(self, profile: EndpointProfile) -> UpstreamClient:
        api_key = self.api_key_for(profile)
        if self.settings.upstream_mode == "local_proxy" and self.settings.local_proxy_base_url:
            base_url = self.settings.local_proxy_base_url
        else:
            base_url = profile.base_url
        return UpstreamClient(
            base_url,
            api_key=api_key,
            timeout=profile.timeout or self.settings.request_timeout,
            verify_tls=self.settings.verify_upstream_tls,
            extra_headers=profile.extra_headers,
            api_format=profile.api_format,
        )

    # --- Gateway 生命週期 -------------------------------------------------
    def start(self) -> Tuple[bool, str]:
        with self._lock:
            if self._server is not None and self._server.running:
                return False, "Gateway 已在執行中。"
            profile = self.active_profile()
            if profile is None:
                return False, "尚未建立任何 API 設定。請先到「API 設定」頁新增一組設定。"
            if not profile.base_url:
                return False, f"設定「{profile.display_name}」尚未填寫 Base URL。"
            api_key = self.api_key_for(profile)
            if not api_key:
                return False, f"設定「{profile.display_name}」尚未填寫 API Key（需存入 Keychain）。"
            token = self.ensure_token()
            cert_path, key_path = self._cert_path(), self._key_path()
            if self.settings.use_tls:
                info, regenerated = ensure_certificate()
                cert_path, key_path = info.cert_path, info.key_path or key_path
                if regenerated:
                    log.info("憑證已重新產生（SAN 已涵蓋目前區網 IP）。")
            options = GatewayOptions(
                host=self.settings.bind_address,
                port=self.settings.port,
                use_tls=self.settings.use_tls,
                cert_path=cert_path,
                key_path=key_path,
                token=token,
                require_token=True,
                allowed_origins=list(self.settings.allowed_origins),
                ip_allowlist=list(self.settings.ip_allowlist),
                model_aliases=self.effective_aliases(profile),
                fallback_model=profile.model_id,
                upstream=self._build_upstream(profile),
                api_format=profile.api_format,
                timeout=self.settings.request_timeout,
                log_store=self.log_store,
            )
            server = GatewayServer(options, self.log_store)
            try:
                server.start()
            except GatewayError as exc:
                return False, str(exc)
            self._server = server
            info = server.info()
            message = f"Gateway 已啟動：{self.gateway_url()}"
            if self.settings.use_tls:
                message += "（HTTPS 憑證請確認已安裝信任）"
            return True, message

    def stop(self) -> Tuple[bool, str]:
        with self._lock:
            server, self._server = self._server, None
        if server is None:
            return False, "Gateway 尚未啟動。"
        server.stop()
        return True, "Gateway 已停止。"

    def auto_start_gateway(self) -> Tuple[bool, str]:
        """依設定決定是否在 App 啟動時自動開啟 Gateway。

        Office 外plug 需要 Gateway 一直開著；使用者忘記開就會看到「Connection error」。
        """
        if not self.settings.auto_start_gateway:
            return False, ""
        return self.start()

    def restart(self) -> Tuple[bool, str]:
        self.stop()
        time.sleep(0.2)
        return self.start()

    def apply_upstream_change(self) -> Tuple[bool, str]:
        """設定變更後，讓執行中的 Gateway 立刻套用新的上游設定。

        少了這一段，使用者改了「模型 ID／Base URL／逾時」之後，
        執行中的 Gateway 還是照舊的上游在跑，症狀是「設定改了沒反應」；
        模型對不上時上游會直接回 400（unknown model），而且很難看出原因。
        """
        if self._server is None or not self._server.running:
            return True, "Gateway 沒有在執行中；新的設定會在下次啟動時套用。"
        profile = self.active_profile()
        if profile is None or not profile.base_url:
            return False, "Gateway 未重新啟動：使用中的設定缺少 Base URL。"
        if not self.api_key_for(profile):
            return False, "Gateway 未重新啟動：使用中的設定尚未儲存 API Key。"
        ok, message = self.restart()
        if ok:
            message += "（已套用最新的 API 設定）"
        return ok, message

    def runtime_info(self) -> GatewayRuntimeInfo:
        if self._server is None:
            return GatewayRuntimeInfo(running=False)
        return self._server.info()

    def is_running(self) -> bool:
        return self._server is not None and self._server.running

    def shutdown(self) -> None:
        """App 退出時呼叫，確保不留背景程序。"""
        try:
            self.stop()
        except Exception:
            log.exception("關閉 Gateway 時發生例外")
