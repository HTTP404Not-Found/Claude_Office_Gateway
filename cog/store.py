"""設定儲存：API 設定清單與一般設定。

金鑰不存於此——設定檔只記錄 Keychain 帳號名。
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import List, Optional

from .keychain import delete_secret
from .models import AppSettings, EndpointProfile
from .paths import app_support_dir, atomic_write_json, backup_file, read_json

log = logging.getLogger(__name__)


class ProfileStore:
    """API 設定的 CRUD 儲存層。"""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else app_support_dir() / "profiles.json"

    def _load(self) -> List[EndpointProfile]:
        raw = read_json(self.path, default={}) or {}
        items = raw.get("profiles", []) if isinstance(raw, dict) else []
        profiles: List[EndpointProfile] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                profiles.append(EndpointProfile.from_dict(item))
            except Exception as exc:  # pragma: no cover - 保護單筆損毀不影響全部
                log.warning("略過一筆無法解析的設定：%s", exc)
        return profiles

    def _save(self, profiles: List[EndpointProfile]) -> None:
        backup_file(self.path, time.strftime("%Y%m%d-%H%M%S"))
        atomic_write_json(self.path, {
            "version": 1,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "profiles": [p.to_dict() for p in profiles],
        })

    def list(self) -> List[EndpointProfile]:
        return self._load()

    def get(self, profile_id: str) -> Optional[EndpointProfile]:
        for profile in self._load():
            if profile.id == profile_id:
                return profile
        return None

    def save(self, profile: EndpointProfile) -> EndpointProfile:
        profiles = self._load()
        for index, existing in enumerate(profiles):
            if existing.id == profile.id:
                if not profile.created_at:
                    profile.created_at = existing.created_at
                profiles[index] = profile
                break
        else:
            profile.created_at = profile.created_at or time.strftime("%Y-%m-%d %H:%M:%S")
            profiles.append(profile)
        self._save(profiles)
        return profile

    def delete(self, profile_id: str) -> bool:
        profiles = self._load()
        remaining = [p for p in profiles if p.id != profile_id]
        if len(remaining) == len(profiles):
            return False
        target = next((p for p in profiles if p.id == profile_id), None)
        self._save(remaining)
        if target is not None:
            try:
                delete_secret(target.key_account)
            except Exception as exc:
                log.warning("刪除設定時無法清除金鑰：%s", exc)
        return True

    def set_active(self, profile_id: str) -> None:
        settings = SettingsStore().load()
        settings.active_profile_id = profile_id
        SettingsStore().save(settings)


class SettingsStore:
    """一般設定的儲存層。"""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else app_support_dir() / "settings.json"

    def load(self) -> AppSettings:
        raw = read_json(self.path, default={}) or {}
        return AppSettings.from_dict(raw if isinstance(raw, dict) else {})

    def save(self, settings: AppSettings) -> None:
        backup_file(self.path, time.strftime("%Y%m%d-%H%M%S"))
        atomic_write_json(self.path, settings.to_dict())
