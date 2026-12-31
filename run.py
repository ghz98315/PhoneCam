#!/usr/bin/env python3
"""PhoneCam 启动入口 —— 把手机变成电脑摄像头。

用法：
    python run.py                 # 默认 HTTPS 8765 端口，自动探测虚拟摄像头并打开控制台
    python run.py --port 9000
    python run.py --no-vcam       # 只预览/录制，不启用虚拟摄像头
    python run.py --http          # 明文 HTTP（仅调试；手机端无法调用摄像头）
"""
import argparse
import os
import subprocess
import sys
import threading
import time
import webbrowser

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def app_root():
    """应用根目录：开发态=脚本目录；PyInstaller 冻结后=exe 所在目录（data/ 放在它旁边）。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return ROOT


def bundled_ffmpeg():
    """冻结后若内置了 ffmpeg.exe，告知系统优先使用（未内置则依赖 PATH / exe 同目录）。"""
    if not getattr(sys, "frozen", False):
        return
    base = getattr(sys, "_MEIPASS", None)
    if not base:
        return
    for name in ("ffmpeg.exe", "ffmpeg"):
        p = os.path.join(base, name)
        if os.path.isfile(p):
            os.environ.setdefault("PHONECAM_FFMPEG", p)
            d = os.path.dirname(p)
            if d not in os.environ.get("PATH", "").split(os.pathsep):
                os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            return

from app import __version__, certs, net  # noqa: E402
from app.httpd import AppServer  # noqa: E402
from app.hub import Hub  # noqa: E402
from app.log import log, log_err  # noqa: E402


def check_deps():
    """启动时自检第三方依赖，缺失时给出可直接执行的修复指令。"""
    missing = []
    for mod, pkg in (
        ("PIL", "pillow"),
        ("numpy", "numpy"),
        ("pyvirtualcam", "pyvirtualcam"),
        ("qrcode", "qrcode"),
        ("cryptography", "cryptography"),
    ):
        try:
            __import__(mod)
        except Exception:
            missing.append(pkg)
    if missing:
        log_err(
            "当前 Python（%s）缺少依赖：%s —— 请执行  pip install -r requirements.txt  或双击 start.bat 自动安装。"
            % (sys.executable, " ".join(missing))
        )
    return missing


def find_app_browser():
    """找一个可用于「无地址栏应用窗口」的 Chromium 内核浏览器（Edge 优先，其次 Chrome）。"""
    env = os.environ.get("PHONECAM_BROWSER")
    cands = []
    if env:
        cands.append(env)
    roots = [os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
             os.environ.get("LOCALAPPDATA")]
    for r in roots:
        if not r:
            continue
        cands.append(os.path.join(r, "Microsoft", "Edge", "Application", "msedge.exe"))
        cands.append(os.path.join(r, "Google", "Chrome", "Application", "chrome.exe"))
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def app_profile(data_dir):
    """桌面窗口使用的独立浏览器用户目录（与用户日常 Edge/Chrome 隔离）。"""
    return os.path.join(data_dir, "app-window")


def open_app_window(url, data_dir):
    """用 Edge/Chrome 的 --app 模式打开一个没有标签页/地址栏的独立桌面窗口（独立用户目录，不串个人数据）。"""
    exe = find_app_browser()
    if not exe:
        return None
    profile = app_profile(data_dir)
    try:
        os.makedirs(profile, exist_ok=True)
    except Exception:
        pass
    args = [exe, "--app=" + url, "--user-data-dir=" + profile,
            "--window-size=1320,900", "--no-first-run", "--no-default-browser-check",
            "--disable-features=msEdgeSidebarV2,msEdgeDiscover,msEdgeCopilot"]
    try:
        return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log("打开桌面窗口失败：%s" % e)
        return None


def browser_profile_alive(profile):
    """是否仍有 msedge/chrome 进程在使用该独立用户目录。

    Edge 启动器进程不一定是窗口进程：例如版本更新后的 compat-layer relaunch，或把请求转交给已运行实例时，
    最初的 msedge.exe 会立刻退出而窗口由新进程持有。此时 Popen 的 poll() 已返回，但窗口其实还开着，
    所以必须按用户目录再确认一次。返回：>0 还开着；0 已全部退出；-1 探测失败/不支持。
    """
    if os.name != "nt":
        return -1
    env = os.environ.copy()
    env["PHONECAM_PROBE"] = profile
    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$p=$env:PHONECAM_PROBE;"
        "$n=@(Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe'\" | "
        "Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($p,[StringComparison]::OrdinalIgnoreCase) -ge 0 }).Count;"
        "Write-Output $n"
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return int((r.stdout or b"").decode("utf-8", "ignore").strip().splitlines()[-1])
    except Exception:
        return -1


def find_running_instance(port):
    """本机该端口上是否已有 PhoneCam 在运行；有则返回其 /api/status（用于防止重复启动两个实例）。

    Windows 下 SO_REUSEADDR 允许两个进程绑定同一端口，如果不拦，双击两次就会起两个 PhoneCam 抢同一个
    端口和同一个 OBS Virtual Camera，控制台/手机连到谁全靠运气。检测到已有实例时直接复用，不再起新服务。
    """
    import json as _json
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/status" % port, timeout=1.5) as r:
            d = _json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return None
    if isinstance(d, dict) and d.get("ok") and "stream" in d and "vcam" in d:
        return d
    return None


def print_banner(scheme, port, ips, hub, ui_mode="window"):
    console = "http://localhost:%d/" % port
    ui_text = {"window": "桌面窗口", "browser": "浏览器", "none": "仅后台服务，未开界面"}.get(ui_mode, ui_mode)
    line = "=" * 66
    print(line)
    print("  PhoneCam %s —— 把手机变成电脑摄像头" % __version__)
    print(line)
    print("  电脑控制台 : %s（%s）" % (console, ui_text))
    for i, ip in enumerate(ips):
        tag = "手机访问   " if i == 0 else "手机访问(备用)"
        print("  %s: %s://%s:%d/phone" % (tag, scheme, ip, port))
    v = hub.vcam
    if v.available:
        _vsz = v.status()["target_size"]
        print("  虚拟摄像头 : 已就绪 → %s（输出 %d×%d，竖屏直播可在控制台切到 720×1280 / 1080×1920）"
              % (v.device, _vsz[0], _vsz[1]))
    else:
        print("  虚拟摄像头 : 不可用 → %s" % v.error)
    print("  OBS 取流   : http://localhost:%d/live（OBS「浏览器源」直接加载；不占用虚拟摄像头）" % port)
    b = hub.settings.get("beauty") or {}
    print("  人像美颜   : %s（手机端与控制台均可调；磨皮/美白/红润/清晰/锐化 + 调色 + 滤镜）"
          % ("已开启 · 预设 " + b.get("preset", "natural") if b.get("on") else "已关闭"))
    print("  录制目录   : %s（控制台可改）" % (hub.settings.get("record_dir") or hub.rec_dir))
    print("  快照目录   : %s" % hub.cap_dir)
    if scheme == "http":
        print("  [警告] 当前为明文 HTTP：手机浏览器不会允许网页调用摄像头，仅适合本机调试。")
    else:
        print("  连接提示   : 手机与电脑连同一 Wi-Fi，扫码或输入上方地址；")
        print("               首次弹出证书警告选「高级 → 继续前往」，再允许使用摄像头。")
    print("  按 Ctrl+C 退出")
    print(line, flush=True)


def main(argv=None):
    # 输出被重定向/管道时（非终端）统一用 UTF-8，避免 Windows 本地代码页导致乱码
    for _s in (sys.stdout, sys.stderr):
        try:
            if not _s.isatty():
                _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ap = argparse.ArgumentParser(prog="phonecam", description="PhoneCam —— 把手机变成电脑摄像头")
    ap.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    ap.add_argument("--http", action="store_true", help="使用明文 HTTP（仅调试；手机端无法调用摄像头）")
    ap.add_argument("--no-vcam", action="store_true", help="不启用虚拟摄像头输出")
    ap.add_argument("--no-window", action="store_true", help="不开桌面窗口，改为默认浏览器打开控制台")
    ap.add_argument("--no-browser", action="store_true", help="不打开任何界面（只跑后台服务，便于测试/服务化）")
    ap.add_argument("--data-dir", default=os.path.join(app_root(), "data"), help="数据目录（录制/快照/证书/设置）")
    ap.add_argument("--version", action="version", version="PhoneCam " + __version__)
    args = ap.parse_args(argv)

    bundled_ffmpeg()
    check_deps()

    # 单实例：已有 PhoneCam 占着这个端口时不再起新服务（否则两个实例抢端口/虚拟摄像头）
    existing = find_running_instance(args.port)
    if existing is not None:
        console_url = "http://localhost:%d/" % args.port
        log("检测到 PhoneCam 已在运行（端口 %d，版本 %s），直接复用，不再重复启动；在已有的桌面窗口操作即可"
            % (args.port, existing.get("version") or "?"))
        if not args.no_browser:
            if args.no_window:
                webbrowser.open(console_url)
            else:
                open_app_window(console_url, os.path.abspath(args.data_dir))
        return 0

    data_dir = os.path.abspath(args.data_dir)
    for d in ("recordings", "captures", "certs"):
        os.makedirs(os.path.join(data_dir, d), exist_ok=True)

    ips = net.lan_ips()
    use_tls = not args.http
    ssl_ctx = None
    if use_tls:
        ssl_ctx, _cert = certs.ensure_cert(os.path.join(data_dir, "certs"), ips)
        if ssl_ctx is None:
            log_err(
                "未能生成/加载 HTTPS 证书（当前 Python 缺 cryptography，且未找到 openssl）。"
                "请执行 pip install -r requirements.txt 后重试；已临时降级为明文 HTTP。"
            )
            use_tls = False

    scheme = "https" if use_tls else "http"
    hub = Hub(data_dir=data_dir, vcam_auto=not args.no_vcam)
    hub.phone_urls = ["%s://%s:%d/phone" % (scheme, ip, args.port) for ip in ips]
    hub.start()

    try:
        httpd = AppServer(("0.0.0.0", args.port), hub, ssl_context=ssl_ctx if use_tls else None)
    except OSError as e:
        log_err("无法监听端口 %d：%s（端口可能被占用，换一个 --port 试试）" % (args.port, e))
        return 2

    ui_mode = "none" if args.no_browser else ("browser" if args.no_window else "window")
    print_banner(scheme, args.port, ips, hub, ui_mode)

    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.3}, name="http", daemon=True).start()

    console_url = "http://localhost:%d/" % args.port
    win = None
    if ui_mode == "browser":
        threading.Timer(0.4, lambda: webbrowser.open(console_url)).start()
    elif ui_mode == "window":
        win = open_app_window(console_url, data_dir)
        if win is None:
            log("未找到 Edge/Chrome，改用默认浏览器打开控制台")
            threading.Timer(0.4, lambda: webbrowser.open(console_url)).start()

    window_gone = 0
    try:
        while True:
            time.sleep(0.5)
            if win is None or win.poll() is None:
                window_gone = 0
                continue
            # 启动器已退出：按独立用户目录确认窗口是否真的关掉（见 browser_profile_alive 说明）
            alive = browser_profile_alive(app_profile(data_dir))
            if alive > 0:
                window_gone = 0
                time.sleep(1.0)
                continue
            window_gone += 1
            if window_gone >= (3 if alive == 0 else 8):
                log("桌面窗口已关闭，正在退出…")
                break
    except KeyboardInterrupt:
        log("正在退出…")
    finally:
        try:
            hub.shutdown()
        finally:
            httpd.shutdown()
            httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
