"""自簽憑證的產生、信任安裝與信任驗證。

Office 外掛的 WebView 來自 https://pivot.claude.ai，因此：
  * 混合內容限制 → Gateway 必須使用 HTTPS
  * TLS 憑證必須被 macOS 信任，否則 WebView 拒絕連線
  * 憑證的 SAN 必須包含實際使用的位址（區網 IP 與 localhost）

本模組提供：
  generate_self_signed() 產生含正確 SAN 的憑證
  install_trust()         安裝信任（使用者金鑰鏈 / 系統金鑰鏈 + 管理員授權）
  verify_trust()          以 macOS 系統信任評估驗證是否真的受信任
  remove_trust()          移除信任（可逆）
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from .models import TRUST_SYSTEM, TRUST_USER
from .paths import certs_dir

OPENSSL = "/usr/bin/openssl"
SECURITY = "/usr/bin/security"
SYSTEM_KEYCHAIN = "/Library/Keychains/System.keychain"
USER_KEYCHAIN = os.path.expanduser("~/Library/Keychains/login.keychain-db")
CERT_COMMON_NAME = "Claude Office Gateway"


@dataclass
class CertificateInfo:
    cert_path: str = ""
    key_path: str = ""
    subject: str = ""
    san: List[str] = field(default_factory=list)
    not_after: str = ""
    fingerprint_sha256: str = ""
    created_at: str = ""

    @property
    def exists(self) -> bool:
        return bool(self.cert_path) and os.path.exists(self.cert_path)


class CertificateError(RuntimeError):
    pass


def _run(cmd: List[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)


def generate_self_signed(
    ips: Optional[List[str]] = None,
    dns_names: Optional[List[str]] = None,
    days: int = 365,
    common_name: str = "Claude Office Gateway",
    directory: Optional[Path] = None,
) -> CertificateInfo:
    """產生自簽憑證。SAN 同時包含 DNS 名稱與 IP 位址。"""
    ips = [ip for ip in (ips or []) if ip]
    dns_names = [dns for dns in (dns_names or []) if dns]
    if not ips and not dns_names:
        dns_names = ["localhost"]
    target_dir = Path(directory) if directory else certs_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    cert_path = target_dir / "gateway-cert.pem"
    key_path = target_dir / "gateway-key.pem"

    san_parts = [f"DNS:{name}" for name in dns_names] + [f"IP:{ip}" for ip in ips]
    cmd = [
        OPENSSL, "req", "-x509", "-newkey", "rsa:2048",
        "-keyout", str(key_path), "-out", str(cert_path),
        "-days", str(days), "-nodes",
        "-subj", f"/CN={common_name}",
        "-addext", f"subjectAltName={','.join(san_parts)}",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign",
    ]
    proc = _run(cmd)
    if proc.returncode != 0 or not cert_path.exists():
        raise CertificateError(f"憑證產生失敗：{proc.stderr.strip() or proc.stdout.strip()}")
    os.chmod(str(key_path), 0o600)
    info = certificate_info(str(cert_path))
    info.key_path = str(key_path)
    return info


def certificate_info(cert_path: str) -> CertificateInfo:
    """解析憑證內容（subject / SAN / 到期日 / 指纹）。"""
    info = CertificateInfo(cert_path=cert_path)
    if not os.path.exists(cert_path):
        return info
    proc = _run([OPENSSL, "x509", "-in", cert_path, "-noout", "-text", "-fingerprint", "-sha256"])
    text = proc.stdout or ""
    # openssl 的輸出格式隨版本而異（LibreSSL / OpenSSL 大寫小寫、冒號前後空格都不同），
    # 因此這裡的樣式一律忽略大小寫，並容許 "Not After :" 這種寫法。
    match = re.search(r"^\s*Subject:\s*(.+)$", text, re.MULTILINE)
    if match:
        info.subject = match.group(1).strip()
    match = re.search(r"not\s*after\s*[:=]\s*(.+)$", text, re.MULTILINE | re.IGNORECASE)
    if match:
        info.not_after = match.group(1).strip()
    match = re.search(r"Subject Alternative Name:\s*\n\s*(.+)", text)
    if match:
        info.san = [part.strip() for part in match.group(1).split(",") if part.strip()]
    match = re.search(r"sha256\s+fingerprint\s*[:=]\s*([0-9a-f:]+)", text, re.IGNORECASE)
    if match:
        info.fingerprint_sha256 = match.group(1).strip()
    return info


def _osascript_literal(text: str) -> str:
    """把字串包成 AppleScript 字串常數（含正確跳脫）。

    順序很重要：先跳脫反斜線，再跳脫雙引號，否則會把別人已經跳脫的內容再跳脫一次。
    """
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _osascript(cmd: str) -> Tuple[bool, str]:
    """以管理員權限執行 shell 指令（會跳出 macOS 標準授權視窗）。"""
    script = f"do shell script {_osascript_literal(cmd)} with administrator privileges"
    proc = _run(["/usr/bin/osascript", "-e", script], timeout=180)
    output = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0, output.strip()


def _trust_failure(action: str, output: str, cmd: str) -> str:
    """把 security 指令的原始輸出轉成使用者看得懂、且能自行排除的訊息。

    原始輸出有時是整頁 usage 說明，直接貼到畫面上沒有人看得懂，
    但那正是「指令參數有誤」的線索（例如憑證路徑含空格卻沒加引號）。
    """
    text = (output or "").strip()
    first_line = ""
    for line in text.splitlines():
        line = line.strip()
        if line:
            first_line = line
            break
    if not first_line:
        first_line = "未取得錯誤訊息。"
    elif "Usage:" in first_line:
        first_line = "指令參數有誤（通常是路徑含有空格等特殊字元）。"
    elif first_line.startswith("SecTrustSettingsSetTrustSettings"):
        first_line = "系統拒絕了這項信任設定。"
    elif first_line.startswith("SecCertificateAddToKeychain"):
        first_line = "沒有寫入金鑰鏈的權限。"
    return (f"{action}失敗：{first_line}\n"
            "請改用「一般設定 → 憑證信任範圍 → 使用者金鑰鏈」再試，"
            "或手動在終端機執行：\n"
            f"sudo {cmd}")


def _normalize_hash(value: str) -> str:
    """憑證指紋正規化：去掉冒號並轉大寫，讓兩種來源的格式可比對。"""
    return (value or "").replace(":", "").strip().upper()


def _list_cert_hashes(common_name: str, keychain: str) -> List[str]:
    """列出某個金鑰鏈中、Common Name 相同的所有憑證的 SHA-256。"""
    proc = _run([SECURITY, "find-certificate", "-a", "-c", common_name, "-Z", keychain])
    hashes: List[str] = []
    for line in (proc.stdout or "").splitlines():
        if "SHA-256 hash:" in line:
            value = _normalize_hash(line.split(":", 1)[1])
            if value:
                hashes.append(value)
    return hashes


def remove_stale_trust(cert_path: str, scope: str = TRUST_SYSTEM) -> Tuple[int, str]:
    """清掉金鑰鏈中同名、但不是目前這張的舊憑證。

    App 每因網路變更而重新產生一次憑證，就會在金鑰鏈留下一張舊的根憑證。
    累積下來等於在使用者的電腦上留下多張受信任的根憑證，必須定期收拾。
    """
    if not os.path.exists(cert_path):
        return 0, "憑證檔不存在。"
    current = _normalize_hash(certificate_info(cert_path).fingerprint_sha256)
    if not current:
        return 0, "無法取得目前憑證的指紋。"
    keychain = SYSTEM_KEYCHAIN if scope == TRUST_SYSTEM else USER_KEYCHAIN
    stale = [h for h in _list_cert_hashes(CERT_COMMON_NAME, keychain) if h != current]
    if not stale:
        return 0, "沒有需要清理的舊憑證。"
    commands = [
        f"{SECURITY} delete-certificate -Z {shlex.quote(h)} -t {shlex.quote(keychain)}"
        for h in stale
    ]
    joined = " && ".join(commands)
    if scope == TRUST_SYSTEM:
        ok, output = _osascript(joined)
    else:
        proc = _run(["/bin/sh", "-c", joined])
        ok = proc.returncode == 0
        output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if not ok:
        return 0, f"清理舊憑證失敗：{output}"
    return len(stale), f"已清掉 {len(stale)} 張舊憑證。"


def install_trust(cert_path: str, scope: str = TRUST_SYSTEM) -> Tuple[bool, str]:
    """把憑證加入 macOS 信任清單。

    TRUST_SYSTEM：寫入系統金鑰鏈（需要管理員密碼，Office WebView 最可靠）。
    TRUST_USER  ：寫入使用者金鑰鏈（免密碼，但 macOS 仍會要求授權確認，
                   且沙箱化的 Office WebView 可能不採信任使用者金鑰鏈的設定）。
    """
    if not os.path.exists(cert_path):
        return False, "憑證檔不存在。"
    if scope == TRUST_SYSTEM:
        # 路徑一定要加引號：資料目錄在 "Application Support" 底下，含空格，
        # 未加引號會被 shell 拆成兩個參數，security 只會印出一頁 usage。
        cmd = (f"{SECURITY} add-trusted-cert -d -r trustRoot "
               f"-k {shlex.quote(SYSTEM_KEYCHAIN)} {shlex.quote(cert_path)}")
        ok, output = _osascript(cmd)
        if not ok:
            return False, _trust_failure("安裝系統信任", output, cmd)
        message = "已加入系統金鑰鏈信任清單。"
    else:
        cmd_list = [SECURITY, "add-trusted-cert", "-r", "trustRoot", "-k", USER_KEYCHAIN, cert_path]
        proc = _run(cmd_list)
        if proc.returncode != 0:
            return False, f"安裝使用者金鑰鏈信任失敗：{(proc.stderr or proc.stdout).strip()}"
        message = "已加入使用者金鑰鏈信任清單。"
    # 先把目前這張裝好，再清理舊的：順序反過來會有「清完卻來不及裝新的」風險。
    removed, note = remove_stale_trust(cert_path, scope)
    if removed:
        message += f"（{note}）"
    return True, message


def remove_trust(cert_path: str, scope: str = TRUST_SYSTEM) -> Tuple[bool, str]:
    """移除信任設定（可逆）。"""
    keychain = SYSTEM_KEYCHAIN if scope == TRUST_SYSTEM else USER_KEYCHAIN
    if scope == TRUST_SYSTEM:
        cmd = (f"{SECURITY} remove-trusted-cert -d "
               f"-k {shlex.quote(keychain)} {shlex.quote(cert_path)}")
        ok, output = _osascript(cmd)
        if not ok:
            return False, _trust_failure("移除系統信任", output, cmd)
    else:
        proc = _run([SECURITY, "remove-trusted-cert", "-k", keychain, cert_path])
        if proc.returncode != 0:
            return False, (proc.stderr or proc.stdout).strip()
    # 把金鑰鏈裡所有同名憑證（含歷次遺留的舊憑證）一併刪除，才是真正的還原。
    delete_cmd = (f"{SECURITY} delete-certificate -c {shlex.quote(CERT_COMMON_NAME)} "
                  f"-t {shlex.quote(keychain)}")
    if scope == TRUST_SYSTEM:
        _osascript(delete_cmd)
    else:
        _run(["/bin/sh", "-c", delete_cmd])
    label = "系統" if scope == TRUST_SYSTEM else "使用者"
    return True, f"已移除{label}金鑰鏈信任設定（含舊憑證）。"


def verify_trust(cert_path: str) -> Tuple[bool, str]:
    """用 macOS 系統信任評估驗證憑證是否受信任。"""
    if not os.path.exists(cert_path):
        return False, "憑證檔不存在。"
    proc = _run([SECURITY, "verify-cert", "-c", cert_path, "-p", "ssl"])
    output = (proc.stdout or "") + (proc.stderr or "")
    trusted = proc.returncode == 0 and "NOT_TRUSTED" not in output.upper()
    if trusted:
        return True, "系統信任評估：受信任。"
    summary = ""
    for line in output.splitlines():
        if "Cert Verify Result" in line:
            summary = line.strip()
            break
    return False, f"系統信任評估：未受信任。{summary}"
