"""本機網路資訊：偵測可被 Office WebView 連線的區域網路 IP。"""
from __future__ import annotations

import socket
import subprocess
from typing import List


def _ipv4_from_hostname() -> List[str]:
    try:
        hostname = socket.gethostname()
        infos = socket.getaddrinfo(hostname, None, socket.AF_INET)
    except (socket.gaierror, OSError):
        return []
    found: List[str] = []
    for info in infos:
        address = info[4][0]
        if address and address not in found:
            found.append(address)
    return found


def _ipv4_from_ipconfig() -> List[str]:
    found: List[str] = []
    for interface in ("en0", "en1", "en2", "en3"):
        proc = subprocess.run(
            ["/usr/sbin/ipconfig", "getifaddr", interface],
            capture_output=True, text=True, check=False,
        )
        address = (proc.stdout or "").strip()
        if proc.returncode == 0 and address and address not in found:
            found.append(address)
    return found


def lan_ipv4() -> List[str]:
    """回傳所有非 loopback 的 IPv4 位址（依可信度排序）。"""
    candidates: List[str] = []
    for source in (_ipv4_from_ipconfig, _ipv4_from_hostname):
        for address in source():
            if address not in candidates:
                candidates.append(address)
    loopback = {"127.0.0.1", "0.0.0.0"}
    return [a for a in candidates if a not in loopback]


def primary_lan_ipv4() -> str:
    """最可能的區域網路 IP；找不到時回傳空字串。"""
    addresses = lan_ipv4()
    return addresses[0] if addresses else ""


def is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost")
