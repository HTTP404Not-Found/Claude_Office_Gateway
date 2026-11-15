"""可攜性與重裝支援。

需求：App 要能在「另一台 Mac」重新安裝使用。因此：
  * 憑證 SAN 綁定主機的區網 IP → 換機 / 換網路必須重新產生
  * 設定可匯出／匯入（不含金鑰），新機只需重新輸入金鑰
  * 提供完整解除安裝（金鑰鏈項目、憑證信任、資料夾）
  * 啟動環境自我檢查（Python 直譯器等），便於在陌生機器上排除問題
"""
from __future__ import annotations

import json
import platform
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .certs import CertificateInfo, certificate_info, generate_self_signed, remove_trust
from .keychain import SERVICE_NAME, delete_secret
from .models import TRUST_SYSTEM, TRUST_USER
from .netinfo import lan_ipv4
from .paths import app_support_dir, atomic_write_json, ensure_dirs, read_json

SETTINGS_EXPORT_VERSION = 1


@dataclass
class MachineInfo:
    hostname: str = ""
    system: str = ""
    release: str = ""
    machine: str = ""
    python: str = ""
    lan_ips: List[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.lan_ips is None:
            self.lan_ips = []

    def to_dict(self) -> Dict:
        return {
            "hostname": self.hostname,
            "system": self.system,
            "release": self.release,
            "machine": self.machine,
            "python": self.python,
            "lan_ips": list(self.lan_ips),
        }


def machine_info() -> MachineInfo:
    return MachineInfo(
        hostname=platform.node(),
        system=platform.system(),
        release=platform.mac_ver()[0],
        machine=platform.machine(),
        python=sys.version.split()[0],
        lan_ips=lan_ipv4(),
    )


def machine_fingerprint() -> str:
    """主機識別碼：主機名 + 硬體型號。用於判斷設定是否來自別台機器。"""
    return f"{platform.node()}-{platform.machine()}"


def cert_covered_ips(cert_path: str) -> List[str]:
    """從憑證 SAN 取出 IP 條目。"""
    info = certificate_info(cert_path)
    ips: List[str] = []
    for entry in info.san:
        text = entry.strip()
        if text.upper().startswith("IP:"):
            ips.append(text[3:].strip())
        elif text.upper().startswith("IP ADDRESS:"):
            ips.append(text.split(":", 1)[1].strip())
    return ips


def certificate_covers(cert_path: str, required_ips: List[str], required_dns: Optional[List[str]] = None) -> Tuple[bool, str]:
    """檢查憑證是否涵蓋所有需要的位址與名稱。

    換機或換網路後，舊憑證的 SAN 不含新的區網 IP → 必須重新產生。
    """
    if not cert_path or not Path(cert_path).exists():
        return False, "尚未產生憑證。"
    info = certificate_info(cert_path)
    if not info.exists:
        return False, "憑證檔不存在。"
    covered_ips = cert_covered_ips(cert_path)
    missing = [ip for ip in required_ips if ip not in covered_ips]
    missing_dns = [dns for dns in (required_dns or []) if f"DNS:{dns}" not in info.san]
    if missing or missing_dns:
        parts = []
        if missing:
            parts.append("IP " + "、".join(missing))
        if missing_dns:
            parts.append("名稱 " + "、".join(missing_dns))
        return False, "憑證未涵蓋：" + "、".join(parts) + "（換電腦或換網路時需重新產生）。"
    if info.not_after:
        # not_after 格式為 "Nov 13 20:37:36 2027 GMT"
        try:
            import calendar
            import time as _time
            parts = info.not_after.replace(" GMT", "").split()
            month = parts[0]
            day = int(parts[1])
            year = int(parts[-1])
            months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
            expiry = calendar.timegm((year, months.index(month) + 1, day, parts[2].split(":")[0] and int(parts[2].split(":")[0]) or 0, 0, 0, 0, 0, 0))
            if expiry - _time.time() < 7 * 24 * 3600:
                return False, "憑證即將到期（7 天內），建議重新產生。"
        except Exception:
            pass
    return True, "憑證涵蓋所有需要的位址。"


def ensure_certificate(
    cert_path: Optional[Path] = None,
    key_path: Optional[Path] = None,
    regenerate: bool = False,
) -> Tuple[CertificateInfo, bool]:
    """確保有可用憑證；必要時重新產生。回傳 (憑證資訊, 是否重新產生)。"""
    from .paths import certs_dir

    directory = certs_dir()
    cert = Path(cert_path) if cert_path else directory / "gateway-cert.pem"
    key = Path(key_path) if key_path else directory / "gateway-key.pem"
    ips = lan_ipv4()
    dns_names = ["localhost"]

    if not regenerate and cert.exists():
        ok, _ = certificate_covers(str(cert), ips, dns_names)
        if ok and key.exists():
            info = certificate_info(str(cert))
            info.key_path = str(key)
            return info, False

    info = generate_self_signed(ips=ips, dns_names=dns_names, directory=directory)
    info.key_path = str(key)
    return info, True


def export_settings(path: Path, profiles_payload: Dict, settings_payload: Dict) -> Path:
    """匯出設定（絕不包含金鑰）。"""
    payload = {
        "format": "claude-office-gateway-settings",
        "version": SETTINGS_EXPORT_VERSION,
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source_machine": machine_fingerprint(),
        "note": "此檔案不包含任何 API 金鑰；匯入後需重新輸入各設定的金鑰。",
        "profiles": profiles_payload,
        "settings": settings_payload,
    }
    atomic_write_json(Path(path), payload)
    return Path(path)


def import_settings(path: Path) -> Dict:
    """讀取匯出檔，回傳 {profiles, settings}；格式不正確時拋出 ValueError。"""
    raw = read_json(Path(path), default=None)
    if not isinstance(raw, dict) or raw.get("format") != "claude-office-gateway-settings":
        raise ValueError("不是本 App 匯出的設定檔。")
    return {
        "profiles": raw.get("profiles") or {},
        "settings": raw.get("settings") or {},
        "source_machine": raw.get("source_machine", ""),
        "exported_at": raw.get("exported_at", ""),
    }


def uninstall(remove_app_data: bool = True, remove_trust_settings: bool = True) -> Dict[str, str]:
    """解除安裝：清除金鑰鏈項目、憑證信任與本機資料。"""
    report: Dict[str, str] = {}
    ensure_dirs()

    # 1. 清除金鑰鏈中本 App 的所有項目
    removed = 0
    proc = subprocess.run(
        ["/usr/bin/security", "dump-keychain", str(Path.home() / "Library/Keychains/login.keychain-db")],
        capture_output=True, text=True, check=False,
    )
    accounts = set()
    for line in (proc.stdout or "").splitlines():
        if '"acct"<blob>=' in line:
            account = line.split('"acct"<blob>=', 1)[1].strip().strip('"')
            if account.startswith("profile:") or account == "gateway-token":
                accounts.add(account)
    for account in accounts:
        try:
            if delete_secret(account):
                removed += 1
        except Exception as exc:
            report.setdefault("keychain_errors", "")
            report["keychain_errors"] += f"{account}: {exc}; "
    report["keychain"] = f"已移除 {removed} 筆金鑰鏈項目"

    # 2. 移除憑證信任
    from .paths import certs_dir
    cert = certs_dir() / "gateway-cert.pem"
    if remove_trust_settings and cert.exists():
        for scope in (TRUST_SYSTEM, TRUST_USER):
            try:
                remove_trust(str(cert), scope)
            except Exception:
                pass
        report["trust"] = "已嘗試移除憑證信任設定"

    # 3. 移除本機資料
    if remove_app_data:
        target = app_support_dir()
        if target.exists():
            shutil.rmtree(str(target), ignore_errors=True)
        report["data"] = f"已刪除 {target}"
    else:
        report["data"] = "已保留本機資料"
    return report


def interpreter_candidates() -> List[str]:
    """常見的 Python 3 直譯器位置（供 .app 啟動器與診斷使用）。"""
    return [
        "/usr/bin/python3",
        "/opt/homebrew/bin/python3",
        "/usr/local/bin/python3",
        "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
    ]


def tk_version() -> Tuple[float, float]:
    """回傳 (Tk 版本, Tcl 版本)；無法載入時回傳 (0, 0)。"""
    try:
        import tkinter

        return float(tkinter.TkVersion), float(tkinter.TclVersion)
    except Exception:
        return (0.0, 0.0)


def runtime_warnings() -> List[str]:
    """回傳環境警告（不阻擋啟動，但必須讓使用者看到）。"""
    warnings: List[str] = []
    tk_ver, _ = tk_version()
    mac_release = platform.mac_ver()[0]
    major = 0
    if mac_release[:1].isdigit():
        try:
            major = int(mac_release.split(".")[0])
        except ValueError:
            major = 0
    # 實測：macOS 27.2 + Apple 內建 Tk 8.5.9 → 視窗內容整片全黑；換成 Tk 9.0 即正常。
    if tk_ver and tk_ver < 8.6 and major >= 26:
        warnings.append(
            f"偵測到 macOS {mac_release} 搭配 Tcl/Tk {tk_ver}："
            "Apple 內建的 Tk 8.5 會讓視窗內容無法繪製（本機實測為整片全黑）。"
            "請改用本 App 內附的 Python（Tk 9.0）啟動，或自行安裝新版 Tcl/Tk。"
        )
    if tk_ver and tk_ver < 8.6 and major < 26:
        warnings.append(
            f"目前使用 Tcl/Tk {tk_ver}（非內附版本），部分 macOS 版本會有畫面繪製問題，"
            "建議改用 App 內附的 Python 啟動。"
        )
    return warnings


def check_runtime() -> Tuple[bool, str]:
    """檢查目前執行環境是否可用於本 App。"""
    if sys.version_info < (3, 8):
        return False, f"需要 Python 3.8 以上，目前為 {sys.version.split()[0]}"
    if platform.system() != "Darwin":
        return False, "本 App 目前僅支援 macOS。"
    try:
        import tkinter  # noqa: F401
    except ImportError:
        return False, "找不到 tkinter（圖形介面元件）。請安裝 Command Line Tools：xcode-select --install"
    tk_ver, _ = tk_version()
    tk_text = f"、Tcl/Tk {tk_ver}" if tk_ver else ""
    return True, f"執行環境正常：Python {sys.version.split()[0]}、{platform.mac_ver()[0]}{tk_text}。"


# --- 跨機器搬移支援 -------------------------------------------------------------
# 換一台 Mac 重裝時，需要能分辨「這份設定是不是別台機器帶過來的」，
# 因為：
#   * 自簽憑證的 SAN 綁定舊機器的區網 IP → 新機必須重新產生
#   * API 金鑰存在舊機器的 Keychain → 新機無法搬運，必須重新輸入
INSTALL_RECORD_FILENAME = "install-record.json"


def _hardware_uuid() -> str:
    """取 macOS 的硬體 UUID（IOPlatformUUID）。

    主機名稱可能被使用者改過，硬體 UUID 才是「同一台機器」較可靠的判準。
    取不到就回傳空字串。
    """
    try:
        proc = subprocess.run(
            ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
            capture_output=True, text=True, check=False, timeout=10,
        )
        match = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', proc.stdout or "")
        if match:
            return match.group(1)
    except Exception:
        pass
    return ""


def current_machine_profile() -> Dict[str, str]:
    """本機識別資訊（寫入安裝紀錄 / 設定匯出檔）。"""
    tk_ver, _ = tk_version()
    return {
        "fingerprint": machine_fingerprint(),
        "hardware_uuid": _hardware_uuid(),
        "hostname": platform.node(),
        "arch": platform.machine(),
        "macos": platform.mac_ver()[0],
        "python": sys.version.split()[0],
        "tk": str(tk_ver),
    }


def install_record_path() -> Path:
    return app_support_dir() / INSTALL_RECORD_FILENAME


def read_install_record() -> Dict:
    """讀取本機安裝紀錄；沒有則回傳空字典。"""
    raw = read_json(install_record_path(), default={})
    return raw if isinstance(raw, dict) else {}


def write_install_record(record: Dict) -> Path:
    from .paths import atomic_write_json

    atomic_write_json(install_record_path(), record)
    return install_record_path()


def ensure_install_record() -> Dict:
    """建立／更新本機安裝紀錄。

    首次啟動會記下「這台機器」；之後每次啟動更新 last_seen。
    若記錄的硬體 UUID 與目前不符（例如使用者複製了整個資料夾到另一台 Mac），
    會重新綁定到目前這台機器，並標記 had_reset 供 UI 提示。
    """
    profile = current_machine_profile()
    record = read_install_record()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    if not record:
        record = {
            "format": "claude-office-gateway-install",
            "version": 1,
            "first_seen": now,
            "had_reset": False,
        }
    previous_uuid = record.get("hardware_uuid", "")
    if previous_uuid and profile["hardware_uuid"] and previous_uuid != profile["hardware_uuid"]:
        # 資料夾被整包複製到另一台機器：重新綁定，並記錄曾經重置。
        record["had_reset"] = True
        record["reset_at"] = now
        record["previous_hostname"] = record.get("hostname", "")
    record.update({
        "last_seen": now,
        "hostname": profile["hostname"],
        "arch": profile["arch"],
        "macos": profile["macos"],
        "hardware_uuid": profile["hardware_uuid"] or previous_uuid,
        "fingerprint": profile["fingerprint"],
    })
    write_install_record(record)
    return record


def detect_foreign_source(export_payload: Dict) -> Tuple[bool, str]:
    """判斷匯出檔是否來自另一台機器。

    回傳 (是否其他機器, 來源機器描述)。
    """
    source = str((export_payload or {}).get("source_machine") or "")
    if not source:
        return False, ""
    current = machine_fingerprint()
    if source == current:
        return False, source
    return True, source


def plan_migration(export_payload: Dict, current_profile_ids: Optional[List[str]] = None) -> Dict:
    """先「預覽」搬移結果，讓 UI 在套用前先告知使用者會發生什麼事。"""
    profiles = ((export_payload or {}).get("profiles") or {}).get("profiles") or []
    existing = set(current_profile_ids or [])
    foreign, source = detect_foreign_source(export_payload)
    return {
        "profile_count": len(profiles),
        "new_profiles": [p.get("name") or p.get("id", "") for p in profiles
                         if p.get("id") not in existing],
        "overwrite_profiles": [p.get("name") or p.get("id", "") for p in profiles
                               if p.get("id") in existing],
        "foreign_machine": foreign,
        "source_machine": source,
        "current_machine": machine_fingerprint(),
        "needs_api_key": True,  # 金鑰存於 Keychain，永遠不隨設定檔搬運
        "certificate_note": "憑證的 SAN 綁定區網 IP，搬移後會自動重新產生。",
    }
