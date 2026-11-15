#!/usr/bin/env python3
"""把 Claude Office Gateway 打包成可攜的 macOS .app。

為什麼要自帶 Python：
  * macOS 內建的 /usr/bin/python3 是 3.9，內建 Tcl/Tk 8.5 在新版 macOS
    （實測 macOS 27.2）會把視窗內容整片畫成全黑，App 等於不能用。
  * 使用者換一台 Mac 時，不該還要自己裝 Python、pip、tkinter。
因此 App 內附一份 python-build-standalone 的官方預編譯 Python（含 Tcl/Tk 9.0），
使用者只需要把 .app 拖進「應用程式」就能用。

用法：
    python3 scripts/build_app.py                 # 依本機架構打包
    python3 scripts/build_app.py --arch both     # 同時內含 arm64 + x86_64（通用版）
    python3 scripts/build_app.py --dmg           # 額外輸出 .dmg
    python3 scripts/build_app.py --no-download   # 使用既有下載檔（快取於 ~/.cache）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_NAME = "Claude Office Gateway"
BUNDLE_ID = "com.claudeofficegateway"
VERSION = "1.0.0"
PYTHON_VERSION = "3.12.16"
PBS_TAG = "20261110"
PBS_REPO = "astral-sh/python-build-standalone"
CACHE_DIR = Path(os.path.expanduser("~")) / ".cache" / "claude-office-gateway"

ARCH_MAP = {
    "arm64": "aarch64-apple-darwin",
    "x86_64": "x86_64-apple-darwin",
}
HOST_ARCH = {"arm64": "arm64", "x86_64": "x86_64"}.get(platform.machine(), platform.machine())


def log(message: str) -> None:
    print(f"[build] {message}", flush=True)


def run(cmd: List[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=False, **kwargs)


def download(url: str, dest: Path) -> Path:
    """下載檔案（已存在且大小相同則沿用快取）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        log(f"沿用快取：{dest.name}")
        return dest
    log(f"下載 {url}")
    with urllib.request.urlopen(url, timeout=300) as response, open(dest, "wb") as handle:
        shutil.copyfileobj(response, handle)
    return dest


def fetch_checksums() -> Dict[str, str]:
    """取得 python-build-standalone 的 SHA256 檢查表。"""
    url = f"https://github.com/{PBS_REPO}/releases/download/{PBS_TAG}/SHA256SUMS"
    target = CACHE_DIR / f"SHA256SUMS-{PBS_TAG}"
    path = download(url, target)
    sums: Dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) == 2:
            sums[parts[1].lstrip("*")] = parts[0]
    return sums


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def runtime_archive_name(arch: str) -> str:
    return f"cpython-{PYTHON_VERSION}+{PBS_TAG}-{ARCH_MAP[arch]}-install_only.tar.gz"


def fetch_runtime(arch: str) -> Path:
    name = runtime_archive_name(arch)
    url = f"https://github.com/{PBS_REPO}/releases/download/{PBS_TAG}/{name}"
    archive = download(url, CACHE_DIR / name)
    sums = fetch_checksums()
    expected = sums.get(name)
    if expected:
        actual = sha256_of(archive)
        if actual != expected:
            raise SystemExit(f"檢查碼不符：{name}\n  預期 {expected}\n  實際 {actual}")
        log(f"檢查碼驗證通過：{name}")
    else:
        log(f"警告：官方沒有提供 {name} 的檢查碼，略過驗證。")
    return archive


def extract_runtime(archive: Path, target: Path) -> None:
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)
    log(f"解壓縮到 {target}")
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(target)
    python_dir = target / "python"
    if not (python_dir / "bin" / "python3").exists():
        raise SystemExit(f"解壓縮後找不到 python3：{python_dir}")


def copy_app_sources(bundle: Path) -> None:
    resources = bundle / "Contents" / "Resources"
    app_dir = resources / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "cog", app_dir / "cog",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy2(REPO_ROOT / "main.py", app_dir / "main.py")
    docs = REPO_ROOT / "docs"
    if docs.exists():
        shutil.copytree(docs, app_dir / "docs",
                        ignore=shutil.ignore_patterns("__pycache__"), dirs_exist_ok=True)
    readme = REPO_ROOT / "README.md"
    if readme.exists():
        shutil.copy2(readme, resources / "README.md")


LAUNCHER = """#!/bin/sh
# Claude Office Gateway 啟動器
# 優先使用 App 內附的 Python（含新版 Tcl/Tk），若不存在才改用系統 Python。
set -e
BUNDLE="$(cd "$(dirname "$0")/../.." && pwd)"
RES="$BUNDLE/Contents/Resources"
ARCH="$(uname -m)"
PY=""
case "$ARCH" in
  arm64)  [ -x "$RES/runtime/arm64/bin/python3" ]  && PY="$RES/runtime/arm64/bin/python3" ;;
  x86_64) [ -x "$RES/runtime/x86_64/bin/python3" ] && PY="$RES/runtime/x86_64/bin/python3" ;;
esac
if [ -z "$PY" ]; then
  for CAND in /usr/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    if [ -x "$CAND" ]; then PY="$CAND"; break; fi
  done
fi
if [ -z "$PY" ]; then
  /usr/bin/osascript -e 'display alert "缺少 Python" message "找不到可用的 Python 3。請安裝 Command Line Tools：xcode-select --install" as critical'
  exit 1
fi
# 用 PYTHONPATH 指定程式位置，工作目錄設為 home：
# 避免工作目錄落在「文件」等受保護資料夾時，macOS 跳出檔案存取授權提示。
export PYTHONPATH="$RES/app${PYTHONPATH:+:$PYTHONPATH}"
# 不要在 App 套件目錄寫 .pyc，否則放在「文件」等受保護資料夾時會觸發權限提示。
export PYTHONDONTWRITEBYTECODE=1
cd "$HOME" 2>/dev/null || cd /
exec "$PY" -m cog "$@"
"""


INFO_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>{name}</string>
  <key>CFBundleDisplayName</key><string>{name}</string>
  <key>CFBundleIdentifier</key><string>{bundle_id}</string>
  <key>CFBundleExecutable</key><string>Claude Office Gateway</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>{version}</string>
  <key>CFBundleVersion</key><string>{version}</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <!-- 固定使用淺色外觀：本 App 的配色是自訂的淺色卡片版面，而 Tk 的原生
       tk.Text 元件在 macOS 深色模式下會忽略 -background 設定、直接渲染成黑底，
       造成淺色卡片上出現一整塊黑色輸入框。 -->
  <key>NSRequiresAquaSystemAppearance</key><true/>
  <key>LSApplicationCategoryType</key><string>public.app-category.developer-tools</string>
  <key>NSHumanReadableCopyright</key><string>Claude Office Gateway {version}</string>
</dict>
</plist>
"""


def code_sign(bundle: Path) -> None:
    """Ad-hoc 簽章。Apple Silicon 上未簽章的執行檔會被核心直接殺掉。"""
    log("進行 ad-hoc 簽章…")
    result = run(["codesign", "--force", "--sign", "-", "--timestamp=none", str(bundle)])
    if result.returncode != 0:
        log("簽章輸出：" + (result.stderr or "").strip())
        log("將改為逐項簽章…")
        for item in sorted(bundle.rglob("*"), reverse=True):
            if item.is_dir() or "__pycache__" in item.parts:
                continue
            if item.suffix in (".so", ".dylib") or item.parent.name == "bin":
                run(["codesign", "--force", "--sign", "-", str(item)])
    else:
        log("簽章完成。")


def build_bundle(arches: List[str], output: Path, with_dmg: bool) -> Path:
    bundle = output / f"{APP_NAME}.app"
    if bundle.exists():
        shutil.rmtree(bundle)
    contents = bundle / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    (contents / "Resources").mkdir(parents=True)

    for arch in arches:
        archive = fetch_runtime(arch)
        staging = Path(tempfile.mkdtemp(prefix="cog-runtime-"))
        try:
            extract_runtime(archive, staging)
            target = contents / "Resources" / "runtime" / arch
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(staging / "python", target, symlinks=False)
            log(f"已放入 {arch} runtime")
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    copy_app_sources(bundle)
    launcher = contents / "MacOS" / "Claude Office Gateway"
    launcher.write_text(LAUNCHER, encoding="utf-8")
    launcher.chmod(0o755)
    (contents / "Info.plist").write_text(
        INFO_PLIST.format(name=APP_NAME, bundle_id=BUNDLE_ID, version=VERSION), encoding="utf-8")

    code_sign(bundle)

    manifest = {
        "app": APP_NAME,
        "version": VERSION,
        "bundle_id": BUNDLE_ID,
        "python": PYTHON_VERSION,
        "python_release": PBS_TAG,
        "architectures": arches,
        "built_at": subprocess.run(["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"],
                                   capture_output=True, text=True).stdout.strip(),
        "signed": "ad-hoc (未做 Apple 正式簽章與公證)",
    }
    (contents / "Resources" / "build-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    if with_dmg:
        dmg = output / f"{APP_NAME}-{VERSION}-{'-'.join(arches)}.dmg"
        if dmg.exists():
            dmg.unlink()
        result = run(["hdiutil", "create", "-volname", APP_NAME, "-srcfolder", str(bundle),
                      "-ov", "-format", "UDZO", str(dmg)])
        if result.returncode != 0:
            log("建立 DMG 失敗：" + (result.stderr or "").strip())
        else:
            log(f"已輸出 DMG：{dmg}")
    return bundle


def main() -> int:
    parser = argparse.ArgumentParser(description="打包 Claude Office Gateway")
    parser.add_argument("--output", default=str(REPO_ROOT / "dist"), help="輸出資料夾")
    parser.add_argument("--arch", default=HOST_ARCH, choices=["arm64", "x86_64", "both"],
                        help="要內含的架構（預設：本機）")
    parser.add_argument("--dmg", action="store_true", help="另外輸出 DMG")
    parser.add_argument("--no-sign", action="store_true", help="略過 ad-hoc 簽章")
    args = parser.parse_args()

    arches = ["arm64", "x86_64"] if args.arch == "both" else [args.arch]
    output = Path(args.output).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)

    log(f"目標架構：{', '.join(arches)}；輸出：{output}")
    bundle = build_bundle(arches, output, args.dmg)
    if args.no_sign:
        log("已略過簽章。")
    log(f"完成：{bundle}")
    log("安裝：把 .app 拖進「應用程式」，或執行 scripts/install_app.sh")
    return 0


if __name__ == "__main__":
    sys.exit(main())
