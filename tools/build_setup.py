#!/usr/bin/env python3
"""把 PhoneCam.exe 与安装向导打包成单文件安装程序 PhoneCamSetup.exe（PyInstaller）。

前置：已执行 tools/build_exe.py 生成 dist/PhoneCam.exe。
用法（在 phonecam 目录下）：
    python tools/build_setup.py

产物：dist/PhoneCamSetup.exe —— 双击进入安装向导；支持 --silent / --uninstall 静默参数。
说明：需要带 tkinter 的 Python（官方 Windows 安装包自带）。只写项目内 dist/ 与 build/，不写桌面。
"""
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def sync_setup_version():
    """把 app/__init__.py 的版本号同步进 tools/setup_app.py（安装器界面与注册表显示用）。"""
    try:
        init = open(os.path.join(ROOT, "app", "__init__.py"), encoding="utf-8").read()
        m = re.search(r'__version__\s*=\s*"([^"]+)"', init)
        if not m:
            return
        ver = m.group(1)
        p = os.path.join(ROOT, "tools", "setup_app.py")
        s = open(p, encoding="utf-8").read()
        s2 = re.sub(r'(APP_VERSION\s*=\s*")[^"]+(")', lambda mm: mm.group(1) + ver + mm.group(2), s, count=1)
        if s2 != s:
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(s2)
            print("已同步安装器版本号 -> %s" % ver)
    except Exception as e:
        print("同步安装器版本号失败（忽略）：%s" % e)


def main():
    sync_setup_version()
    app = os.path.join(ROOT, "dist", "PhoneCam.exe")
    if not os.path.isfile(app):
        print("未找到 dist/PhoneCam.exe，请先执行：%s tools/build_exe.py" % sys.executable)
        return 2
    try:
        import tkinter  # noqa: F401
        import PyInstaller  # noqa: F401
    except Exception as e:
        print("缺少依赖（需要 tkinter 与 PyInstaller）：%s" % e)
        return 2
    dist = os.path.join(ROOT, "dist")
    build = os.path.join(ROOT, "build", "setup")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "PhoneCamSetup",
        "--add-data", app + os.pathsep + ".",
        "--distpath", dist,
        "--workpath", os.path.join(build, "work"),
        "--specpath", build,
        os.path.join(ROOT, "tools", "setup_app.py"),
    ]
    icon = os.path.join(ROOT, "tools", "icon.ico")
    if os.path.isfile(icon):
        cmd += ["--icon", icon]
    print("== 打包安装程序 ==")
    rc = subprocess.call(cmd, cwd=ROOT)
    if rc != 0:
        print("打包失败，退出码 %d" % rc)
        return rc
    out = os.path.join(dist, "PhoneCamSetup.exe")
    if os.path.isfile(out):
        print("安装程序已生成：%s（%.1f MB）" % (out, os.path.getsize(out) / 1048576.0))
        return 0
    print("未找到输出文件：%s" % out)
    return 1


if __name__ == "__main__":
    sys.exit(main())
