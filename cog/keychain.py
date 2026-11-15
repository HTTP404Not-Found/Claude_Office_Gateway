"""macOS Keychain 存取。

優先使用 ctypes 直接呼叫 Security.framework（避免金鑰出現在命令列行程參數中）；
若該 API 不可用則退回 /usr/bin/security 指令。

只提供「通用密碼項目」服務名稱 + 帳號名稱的存取，應用程式所有機密都以此模型存放：
    service = "com.claudeofficegateway"
    account = "profile:<id>"  或  "gateway-token"
"""
from __future__ import annotations

import ctypes
import ctypes.util
import logging
import subprocess
from typing import List, Optional, Tuple

log = logging.getLogger(__name__)

SERVICE_NAME = "com.claudeofficegateway"
_OSSTATUS_OK = 0
_ERR_ITEM_NOT_FOUND = -25300
_ERR_DUPLICATE = -25299

_SECURITY_CACHE: Optional["_SecurityFramework"] = None


class KeychainError(RuntimeError):
    """Keychain 操作失敗。"""


class _SecurityFramework:
    """Security.framework 通用密碼項目的 ctypes 包裝。"""

    def __init__(self) -> None:
        path = ctypes.util.find_library("Security")
        if not path:
            path = "/System/Library/Frameworks/Security.framework/Security"
        self.lib = ctypes.cdll.LoadLibrary(path)
        lib = self.lib
        lib.SecKeychainFindGenericPassword.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p,
            ctypes.c_uint32, ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.SecKeychainFindGenericPassword.restype = ctypes.c_int32
        lib.SecKeychainAddGenericPassword.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p,
            ctypes.c_uint32, ctypes.c_char_p,
            ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.SecKeychainAddGenericPassword.restype = ctypes.c_int32
        lib.SecKeychainItemModifyAttributesAndData.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
        ]
        lib.SecKeychainItemModifyAttributesAndData.restype = ctypes.c_int32
        lib.SecKeychainItemDelete.argtypes = [ctypes.c_void_p]
        lib.SecKeychainItemDelete.restype = ctypes.c_int32
        lib.SecKeychainItemFreeContent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.SecKeychainItemFreeContent.restype = ctypes.c_int32
        lib.SecKeychainCopyDefault.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        lib.SecKeychainCopyDefault.restype = ctypes.c_int32

    def _default_keychain(self) -> ctypes.c_void_p:
        ref = ctypes.c_void_p()
        status = self.lib.SecKeychainCopyDefault(ctypes.byref(ref))
        if status != _OSSTATUS_OK:
            raise KeychainError(f"無法取得預設金鑰鏈（OSStatus {status}）")
        return ref

    def find(self, service: str, account: str) -> Optional[Tuple[str, ctypes.c_void_p]]:
        length = ctypes.c_uint32(0)
        data = ctypes.c_void_p()
        item = ctypes.c_void_p()
        status = self.lib.SecKeychainFindGenericPassword(
            self._default_keychain(),
            len(service), service.encode("utf-8"),
            len(account), account.encode("utf-8"),
            ctypes.byref(length), ctypes.byref(data), ctypes.byref(item),
        )
        if status == _ERR_ITEM_NOT_FOUND:
            return None
        if status != _OSSTATUS_OK:
            raise KeychainError(f"Keychain 查詢失敗（OSStatus {status}）")
        try:
            secret = ctypes.string_at(data, length.value).decode("utf-8")
        finally:
            self.lib.SecKeychainItemFreeContent(None, data)
        return secret, item

    def add(self, service: str, account: str, secret: str) -> None:
        payload = secret.encode("utf-8")
        item = ctypes.c_void_p()
        status = self.lib.SecKeychainAddGenericPassword(
            self._default_keychain(),
            len(service), service.encode("utf-8"),
            len(account), account.encode("utf-8"),
            len(payload), ctypes.cast(ctypes.create_string_buffer(payload), ctypes.c_void_p),
            ctypes.byref(item),
        )
        if status == _ERR_DUPLICATE:
            raise KeychainError("Keychain 已存在同名項目")
        if status != _OSSTATUS_OK:
            raise KeychainError(f"Keychain 寫入失敗（OSStatus {status}）")

    def update(self, item: ctypes.c_void_p, secret: str) -> None:
        payload = secret.encode("utf-8")
        status = self.lib.SecKeychainItemModifyAttributesAndData(
            item, None, len(payload), ctypes.cast(ctypes.create_string_buffer(payload), ctypes.c_void_p)
        )
        if status != _OSSTATUS_OK:
            raise KeychainError(f"Keychain 更新失敗（OSStatus {status}）")

    def delete_item(self, item: ctypes.c_void_p) -> None:
        status = self.lib.SecKeychainItemDelete(item)
        if status != _OSSTATUS_OK:
            raise KeychainError(f"Keychain 刪除失敗（OSStatus {status}）")


def _framework() -> Optional[_SecurityFramework]:
    global _SECURITY_CACHE
    if _SECURITY_CACHE is None:
        try:
            _SECURITY_CACHE = _SecurityFramework()
        except Exception as exc:  # pragma: no cover - 僅在非 macOS 或 framework 異常時觸發
            log.warning("無法載入 Security.framework，改用 security 指令：%s", exc)
            _SECURITY_CACHE = False  # type: ignore[assignment]
    return _SECURITY_CACHE or None


def _cli(args: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/usr/bin/security"] + args,
        capture_output=True, text=True, check=False,
    )


def set_secret(account: str, secret: str, service: str = SERVICE_NAME) -> None:
    """寫入（或覆寫）一筆機密。"""
    framework = _framework()
    if framework is not None:
        try:
            found = framework.find(service, account)
            if found is not None:
                framework.update(found[1], secret)
            else:
                framework.add(service, account, secret)
            return
        except KeychainError:
            raise
        except Exception as exc:
            log.warning("ctypes Keychain 失敗，改用 security 指令：%s", exc)
    payload = secret.encode("utf-8")
    proc = subprocess.run(
        ["/usr/bin/security", "add-generic-password", "-U",
         "-s", service, "-a", account, "-w", secret],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        # 退而求其次：以 stdin 傳入密碼，避免出現在行程參數。
        proc2 = subprocess.run(
            ["/usr/bin/security", "add-generic-password", "-U", "-s", service, "-a", account, "-w"],
            input=payload.decode("utf-8"), capture_output=True, text=True, check=False,
        )
        if proc2.returncode != 0:
            raise KeychainError(f"Keychain 寫入失敗：{proc.stderr.strip()} / {proc2.stderr.strip()}")


def get_secret(account: str, service: str = SERVICE_NAME) -> Optional[str]:
    """讀取機密；不存在回傳 None。"""
    framework = _framework()
    if framework is not None:
        try:
            found = framework.find(service, account)
            return found[0] if found else None
        except Exception as exc:
            log.warning("ctypes Keychain 讀取失敗，改用 security 指令：%s", exc)
    proc = _cli(["find-generic-password", "-s", service, "-a", account, "-w"])
    if proc.returncode != 0:
        if "could not be found" in (proc.stderr or "") or proc.returncode == 44:
            return None
        raise KeychainError(f"Keychain 讀取失敗：{proc.stderr.strip()}")
    return proc.stdout.rstrip("\n")


def delete_secret(account: str, service: str = SERVICE_NAME) -> bool:
    """刪除機密；成功回傳 True，原本就不存在回傳 False。"""
    framework = _framework()
    if framework is not None:
        try:
            found = framework.find(service, account)
            if found is None:
                return False
            framework.delete_item(found[1])
            return True
        except Exception as exc:
            log.warning("ctypes Keychain 刪除失敗，改用 security 指令：%s", exc)
    proc = _cli(["delete-generic-password", "-s", service, "-a", account])
    if proc.returncode != 0:
        if "could not be found" in (proc.stderr or "") or proc.returncode == 44:
            return False
        raise KeychainError(f"Keychain 刪除失敗：{proc.stderr.strip()}")
    return True


def has_secret(account: str, service: str = SERVICE_NAME) -> bool:
    return get_secret(account, service) is not None
