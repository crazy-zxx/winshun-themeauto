# -*- coding: utf-8 -*-
"""打 .wsplugin 包：只收源码和说明，不要 __pycache__、测试产生的数据。

    python tools/build_package.py

产物在工作区根目录：crazy-zxx.themeauto-<版本>.wsplugin
"""

import hashlib
import json
import os
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {"__pycache__", "data", ".git", ".github"}


def package_files():
    files = []
    for base, dirs, names in os.walk(ROOT):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for name in sorted(names):
            if name.endswith((".pyc", ".pyo", ".wsplugin")) or name.startswith("."):
                continue
            files.append(os.path.relpath(os.path.join(base, name), ROOT).replace("\\", "/"))
    return files


def check_manifest(manifest):
    """照 Manifest.cpp 的语义规则拦一遍：这几条 JSON Schema 看不出来。"""
    problems = []
    runtime = manifest.get("runtime") or {}
    resident = runtime.get("mode") == "resident"
    permissions = set(manifest.get("permissions") or [])
    shows_windows = bool(manifest.get("trayMenu")) or bool(manifest.get("pictures")) \
        or bool(manifest.get("settingsWindow"))
    if shows_windows and (not resident or "ui" not in permissions):
        problems.append("trayMenu / pictures / settingsWindow 要常驻（runtime.mode resident）并声明 ui 权限")
    if manifest.get("systemSwitches"):
        if not resident or "ui" not in permissions or "system:settings" not in permissions:
            problems.append("systemSwitches 要常驻，并声明 ui 和 system:settings 权限")
        if resident and (runtime.get("start") != "eager" or runtime.get("idleExitSec") != 0):
            problems.append("systemSwitches 要 start eager 和 idleExitSec 0")
    if problems:
        raise SystemExit("清单过不了 Win顺 的校验：\n  " + "\n  ".join(problems))
    return manifest


def main():
    manifest = check_manifest(json.load(open(os.path.join(ROOT, "plugin.json"), encoding="utf-8")))
    target = os.path.join(os.path.dirname(ROOT), "%s-%s.wsplugin" % (manifest["id"], manifest["version"]))
    files = package_files()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_STORED) as archive:
        for relative in files:
            info = zipfile.ZipInfo(relative, (2026, 12, 11, 0, 0, 0))
            info.external_attr = 0o600 << 16
            archive.writestr(info, open(os.path.join(ROOT, relative), "rb").read())
    data = open(target, "rb").read()
    print("%s：%d 个文件，%.1f KB，sha256 %s"
          % (os.path.basename(target), len(files), len(data) / 1024, hashlib.sha256(data).hexdigest()))
    for relative in files:
        print("  " + relative)


if __name__ == "__main__":
    main()
