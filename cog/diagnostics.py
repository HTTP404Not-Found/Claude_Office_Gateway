"""請求日誌與去識別化診斷輸出。

安全原則：日誌預設不記錄完整敏感內容；所有金鑰/token 一律遮蔽。
"""
from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# 常見金鑰樣式：sk-、sk-cp-、Bearer、api key 欄位
_SECRET_PATTERNS = [
    # Authorization: Bearer <token>
    (re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._\-]{6,})"),
     lambda m: "Bearer " + mask_secret(m.group(1))),
    # sk- / sk-cp- 形式的金鑰
    (re.compile(r"sk-[A-Za-z0-9_\-]{6,}"),
     lambda m: mask_secret(m.group(0))),
    # key: value 形式的欄位（值長度需 >= 8，避免誤傷 "Bearer" 之類的字樣）
    (re.compile(r"(?i)\b(x-api-key|api[_-]?key|authorization|proxy-authorization)"
                r"(\s*[:=]\s*)(\"|\')?([^\"\',\s}]{8,})"),
     lambda m: f"{m.group(1)}{m.group(2)}{m.group(3) or ''}{mask_secret(m.group(4))}"),
]

_SENSITIVE_HEADERS = {"x-api-key", "authorization", "proxy-authorization", "cookie", "set-cookie"}


def mask_secret(value: str, keep: int = 4) -> str:
    """把機密縮成前後少量字元，其餘以 * 取代。"""
    if not value:
        return ""
    if len(value) <= keep * 2:
        return "*" * len(value)
    return f"{value[:keep]}***{value[-keep:]}"


def redact_text(text: str) -> str:
    """移除文字中的機密樣式。"""
    if not text:
        return ""
    result = text
    for pattern, replacer in _SECRET_PATTERNS:
        result = pattern.sub(replacer, result)
    return result


def redact_headers(headers: Dict[str, str]) -> Dict[str, str]:
    clean: Dict[str, str] = {}
    for key, value in (headers or {}).items():
        if key.lower() in _SENSITIVE_HEADERS:
            clean[key] = mask_secret(str(value))
        else:
            clean[key] = redact_text(str(value))
    return clean


@dataclass
class LogEntry:
    timestamp: float = field(default_factory=time.time)
    method: str = ""
    path: str = ""
    status: int = 0
    duration_ms: int = 0
    client_ip: str = ""
    upstream: str = ""
    request_bytes: int = 0
    response_bytes: int = 0
    streaming: bool = False
    error: str = ""
    note: str = ""

    @property
    def time_text(self) -> str:
        return time.strftime("%H:%M:%S", time.localtime(self.timestamp))

    def to_dict(self) -> Dict[str, Any]:
        data = {
            "timestamp": self.timestamp,
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.timestamp)),
            "method": self.method,
            "path": self.path,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "client_ip": self.client_ip,
            "upstream": self.upstream,
            "request_bytes": self.request_bytes,
            "response_bytes": self.response_bytes,
            "streaming": self.streaming,
            "error": redact_text(self.error),
            "note": redact_text(self.note),
        }
        return data


class LogStore:
    """執行緒安全的環形日誌緩衝。"""

    def __init__(self, max_entries: int = 500) -> None:
        self._entries: deque = deque()
        self._lock = threading.Lock()
        self._max = 500
        self.set_max(max_entries)

    def set_max(self, max_entries: int) -> None:
        value = max(50, min(5000, int(max_entries)))
        with self._lock:
            self._max = value
            if len(self._entries) > value:
                while len(self._entries) > value:
                    self._entries.popleft()

    def add(self, entry: LogEntry) -> None:
        with self._lock:
            self._entries.append(entry)
            # 必須在每次新增時套用上限，否則「最多保留筆數」設定形同虛設。
            while len(self._entries) > self._max:
                self._entries.popleft()

    def all(self) -> List[LogEntry]:
        with self._lock:
            return list(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def export_json(self, extra: Optional[Dict[str, Any]] = None) -> str:
        payload: Dict[str, Any] = {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "entries": [entry.to_dict() for entry in self.all()],
        }
        if extra:
            payload.update(extra)
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def export_text(self, extra: Optional[Dict[str, Any]] = None) -> str:
        lines = ["# Claude Office Gateway 診斷資訊（已去識別化）",
                 f"產生時間：{time.strftime('%Y-%m-%d %H:%M:%S')}", ""]
        if extra:
            for key, value in extra.items():
                lines.append(f"{key}：{redact_text(str(value))}")
            lines.append("")
        lines.append("## 請求紀錄")
        for entry in self.all():
            lines.append(
                f"{entry.time_text} {entry.method:6s} {entry.path:24s} "
                f"status={entry.status:<4d} {entry.duration_ms:>6d}ms "
                f"stream={'是' if entry.streaming else '否'} "
                f"{entry.client_ip} {redact_text(entry.error or '')}"
            )
        return "\n".join(lines)
