"""應用程式資料目錄、原子寫入與備份機制。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Optional

APP_NAME = "ClaudeOfficeGateway"
BUNDLE_ID = "com.claudeofficegateway"


def home() -> Path:
    return Path(os.path.expanduser("~"))


def app_support_dir() -> Path:
    base = os.environ.get("CLAUDE_OFFICE_GATEWAY_HOME")
    if base:
        return Path(base).expanduser()
    return home() / "Library" / "Application Support" / APP_NAME


def certs_dir() -> Path:
    return app_support_dir() / "certs"


def backups_dir() -> Path:
    return app_support_dir() / "backups"


def logs_dir() -> Path:
    return app_support_dir() / "logs"


def ensure_dirs() -> None:
    for path in (app_support_dir(), certs_dir(), backups_dir(), logs_dir()):
        path.mkdir(parents=True, exist_ok=True)


def atomic_write_json(path: Path, payload: Any) -> None:
    """原子寫入 JSON：先寫暫存檔再 rename，避免中斷時留下半損毀檔案。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, str(path))
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def read_json(path: Path, default: Optional[Any] = None) -> Any:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (json.JSONDecodeError, OSError):
        return default


def backup_file(path: Path, tag: str = "") -> Optional[Path]:
    """備份既有設定檔，回傳備份路徑；檔案不存在時回傳 None。"""
    if not path.exists():
        return None
    ensure_dirs()
    stamp = tag or "backup"
    target = backups_dir() / f"{path.stem}.{stamp}.bak"
    shutil.copy2(str(path), str(target))
    return target
