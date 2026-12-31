#!/usr/bin/env python3
"""把 PhoneCam 电脑端打包为单文件 exe（PyInstaller）。

用法（在 phonecam 目录下）：
    python tools\\build_exe.py                 # 生成 dist\\PhoneCam.exe
    python tools\\build_exe.py --with-ffmpeg   # 同时把 ffmpeg 打进 exe（体积约 +80~150MB）

说明：
- 只打包「电脑端」：HTTPS 服务、控制台页面、虚拟摄像头输出、录制/快照、二维码、证书生成、内置手机端网页。
  手机端本身是网页（免安装），不涉及 exe。
- OBS Virtual Camera 驱动属于系统软件，无法也不应打进 exe：目标电脑需已安装 OBS（或用安装包装过虚拟摄像头）。
- 默认不内置 ffmpeg：把 ffmpeg.exe 放到 PhoneCam.exe 同目录即可录制；或在 PATH 中。
- 输出目录 dist/ 与中间目录 build/ 都在项目内（不写桌面）。
"""
import argparse
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main(argv=None):
    ap = argparse.ArgumentParser(description="打包 PhoneCam 为单文件 exe")
    ap.add_argument("--name", default="PhoneCam", help="exe 名称（默认 PhoneCam）")
    ap.add_argument("--with-ffmpeg", action="store_true", help="把 ffmpeg 一并打进 exe")
    ap.add_argument("--ffmpeg", default=None, help="指定 ffmpeg.exe 路径（配合 --with-ffmpeg）")
    args = ap.parse_args(argv)

    try:
        import PyInstaller  # noqa: F401
    except Exception:
        print("未安装 PyInstaller，请先执行：%s -m pip install pyinstaller" % sys.executable)
        return 2

    dist = os.path.join(ROOT, "dist")
    build = os.path.join(ROOT, "build")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile",
        "--name", args.name,
        "--add-data", os.path.join(ROOT, "web") + os.pathsep + "web",
        "--collect-all", "pyvirtualcam",
        "--collect-all", "qrcode",
        "--hidden-import", "cryptography",
        "--distpath", dist,
        "--workpath", os.path.join(build, "work"),
        "--specpath", build,
        "run.py",
    ]
    icon = os.path.join(ROOT, "tools", "icon.ico")
    if os.path.isfile(icon):
        cmd += ["--icon", icon]
    if args.with_ffmpeg:
        ff = args.ffmpeg or shutil.which("ffmpeg")
        if not ff or not os.path.isfile(ff):
            print("找不到 ffmpeg（可用 --ffmpeg 指定路径）")
            return 2
        cmd += ["--add-binary", os.path.abspath(ff) + os.pathsep + "."]

    print("== 开始打包 ==")
    print(" ".join(cmd))
    rc = subprocess.call(cmd, cwd=ROOT)
    if rc != 0:
        print("打包失败，退出码 %d" % rc)
        return rc
    exe = os.path.join(dist, args.name + (".exe" if os.name == "nt" else ""))
    if os.path.isfile(exe):
        print("打包完成：%s（%.1f MB）" % (exe, os.path.getsize(exe) / 1024.0 / 1024.0))
        print("双击运行即可；数据目录为 exe 同级的 data\\（录制/快照/证书/设置）。")
        return 0
    print("打包命令成功，但未找到输出文件：%s" % exe)
    return 1


if __name__ == "__main__":
    sys.exit(main())
