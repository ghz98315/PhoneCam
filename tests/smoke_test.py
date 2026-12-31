#!/usr/bin/env python3
"""PhoneCam 端到端冒烟测试。

覆盖链路：
  启动 HTTPS 服务 → 页面/接口可用 → 模拟手机 WS 推流 → 状态统计 → 快照 / MJPEG
  → 画面设置下发（含手机端分辨率变化）→ 美颜参数/预设/钳制与下发 → 拍照落盘
  → 录制 MP4（ffprobe 校验）→ 虚拟摄像头激活并送帧 → ffmpeg 从系统 "OBS Virtual Camera"
  实采一帧做像素校验（横屏 1280x720 + 竖屏 720x1280）→ 虚拟摄像头开/关 → 竖屏模式重开
  → 第二部手机接入替换旧连接 → 异常输入 → 设置落盘 → 重启服务验证设置恢复

运行：python tests/smoke_test.py
"""
import base64
import io
import json
import math
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import wave
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

from app.hub import jpeg_size  # noqa: E402
from fake_phone import FakePhone  # noqa: E402

PORT = 8899
HOST = "127.0.0.1"
BASE = "https://%s:%d" % (HOST, PORT)
WSS = "wss://%s:%d" % (HOST, PORT)
DATA = os.path.join(ROOT, "data", "_smoke")
CTX = ssl._create_unverified_context()
RESULTS = []


def check(name, cond, detail=""):
    ok = bool(cond)
    RESULTS.append((name, ok, detail))
    print(("  [PASS] " if ok else "  [FAIL] ") + name + ((" -- " + str(detail)) if detail else ""), flush=True)
    return ok


def http_json(path, data=None, timeout=8):
    body = None if data is None else json.dumps(data).encode("utf-8")
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(BASE + path, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"raw": raw}


def http_raw(path, timeout=8):
    with urllib.request.urlopen(BASE + path, context=CTX, timeout=timeout) as r:
        return r.status, r.headers.get("Content-Type", ""), r.read()


def status():
    return http_json("/api/status")[1]


def control(payload):
    return http_json("/api/control", payload)[1]


def wait_for(pred, timeout=8.0, interval=0.05):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = pred()
            if last:
                return last
        except Exception:
            pass
        time.sleep(interval)
    return None


def _ws_connect_plain(port):
    """明文 HTTP 入口的 WS 客户端握手（模拟浏览器 ws:// 连接）。"""
    from fake_phone import _ClientWS
    raw = socket.create_connection((HOST, port), timeout=8)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = ("GET /ws?role=phone&name=H264Test HTTP/1.1\r\nHost: %s:%d\r\n"
           "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
           "Sec-WebSocket-Version: 13\r\n\r\n" % (HOST, port, key))
    raw.sendall(req.encode("ascii"))
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = raw.recv(4096)
        if not chunk:
            raise RuntimeError("WS 握手失败")
        resp += chunk
    head, _, rest = resp.partition(b"\r\n\r\n")
    if b"101" not in head.split(b"\r\n")[0]:
        raise RuntimeError("WS 握手失败：" + head.split(b"\r\n")[0].decode("latin1", "replace"))
    return _ClientWS(raw, rest)


def read_mjpeg(want_bytes=220000, timeout=10.0):
    raw = socket.create_connection((HOST, PORT), timeout=5)
    s = CTX.wrap_socket(raw, server_hostname=HOST)
    s.sendall(b"GET /stream.mjpeg HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    buf = b""
    end = time.time() + timeout
    while len(buf) < want_bytes and time.time() < end:
        s.settimeout(1.0)
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            break
        if not chunk:
            break
        buf += chunk
    s.close()
    return buf


def _annexb_chunks(data: bytes):
    """把 Annex-B H.264 字节流按「访问单元」切成 PCV1 分片：返回 [(is_key, bytes)]。

    与真实手机端一致：一条 WS 二进制消息 = 一帧（-threads 1 时 1 帧 = 1 个 slice NAL）；
    块内含 IDR（NAL 类型 5）或 SPS（7）记为关键帧。
    """
    nal = []
    i, n = 0, len(data)
    while i < n - 3:
        if data[i] == 0 and data[i + 1] == 0:
            if data[i + 2] == 1:
                nal.append((i, 3)); i += 3; continue
            if data[i + 2] == 0 and i + 3 < n and data[i + 3] == 1:
                nal.append((i, 4)); i += 4; continue
        i += 1
    chunks = []
    cur = bytearray()
    has_vcl = has_key = False
    for k, (st, sc) in enumerate(nal):
        en = nal[k + 1][0] if k + 1 < len(nal) else n
        t = data[st + sc] & 0x1F
        is_vcl = t in (1, 5)
        if has_vcl and (is_vcl or t in (6, 7, 8, 9)):
            chunks.append((has_key, bytes(cur)))
            cur = bytearray(); has_vcl = has_key = False
        cur += data[st:en]
        if is_vcl:
            has_vcl = True
        if t in (5, 7):
            has_key = True
    if cur:
        chunks.append((has_key, bytes(cur)))
    return chunks


def main():
    if os.path.isdir(DATA):
        shutil.rmtree(DATA, ignore_errors=True)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    print("== 启动服务 ==", flush=True)
    srv = subprocess.Popen(
        [sys.executable, "-u", "run.py", "--port", str(PORT), "--data-dir", DATA, "--no-browser"],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
    )

    def _pump():
        for raw in iter(srv.stdout.readline, b""):
            try:
                print("    [srv] " + raw.decode("utf-8", "replace").rstrip(), flush=True)
            except Exception:
                pass

    threading.Thread(target=_pump, daemon=True).start()
    phone = phone2 = None
    try:
        # ---------------------------------------------------------- 1. 服务就绪
        print("== 1. 服务与页面 ==", flush=True)
        ready = wait_for(lambda: http_json("/api/status", timeout=2)[0] == 200, timeout=25)
        if not check("HTTPS 服务启动并返回 /api/status", ready):
            return finish()
        st = status()
        check("初始状态：无手机、虚拟摄像头已探测", st["phone"] is None and st["vcam"]["probed"] is True,
              "vcam.available=%s device=%s" % (st["vcam"]["available"], st["vcam"]["device"]))

        code, ct, body = http_raw("/")
        check("GET / 返回控制台页面", code == 200 and b"PhoneCam" in body and b"stream.mjpeg" in body, ct)
        code, ct, body = http_raw("/phone")
        check("GET /phone 返回手机采集页面", code == 200 and b"getUserMedia" in body and b"role=phone" in body, ct)
        code, ct, body = http_raw("/live")
        check("GET /live 返回纯画面直播页（供 OBS 浏览器源，只拉 MJPEG）",
              code == 200 and b"stream.mjpeg" in body and b"object-fit:contain" in body and b"getUserMedia" not in body, ct)
        # 手机端 PWA（添加到桌面，像 App 一样打开）
        code, ct, mbody = http_raw("/manifest.webmanifest")
        try:
            man = json.loads(mbody.decode("utf-8"))
        except Exception:
            man = {}
        check("GET /manifest.webmanifest 返回 PWA 清单（start_url=/phone、standalone、含图标）",
              code == 200 and "manifest+json" in ct and man.get("start_url") == "/phone"
              and man.get("display") == "standalone" and len(man.get("icons") or []) >= 2, ct)
        ic_png = True
        for ic in ("/icon-192.png", "/icon-512.png", "/icon-maskable-512.png", "/apple-touch-icon.png"):
            c2, t2, b2 = http_raw(ic)
            if not (c2 == 200 and t2.startswith("image/png") and b2[:8] == b"\x89PNG\r\n\x1a\n"):
                ic_png = False
        check("PWA 图标 192 / 512 / maskable / apple-touch 均可访问且为合法 PNG", ic_png)
        code, ct, fav = http_raw("/favicon.ico")
        check("GET /favicon.ico 返回真实图标（ICO 头合法、非空）",
              code == 200 and fav[:4] == b"\x00\x00\x01\x00" and len(fav) > 500, "%s %d bytes" % (ct, len(fav)))
        code, ct, phone_body = http_raw("/phone")
        check("手机页声明 manifest/图标，并带「添加到桌面」提示与电脑地址",
              code == 200 and b'rel="manifest"' in phone_body and b"/manifest.webmanifest" in phone_body
              and b"apple-touch-icon" in phone_body and b"foothint" in phone_body and b"srvAddr" in phone_body, ct)
        check("状态带应用标识与版本号（供单实例检测与控制台显示）",
              st.get("app") == "phonecam" and bool(st.get("version")), str(st.get("version")))
        from app.vcam import describe_error
        e_occ = describe_error("obs", RuntimeError("'obs' backend: virtual camera output could not be started"))
        e_mis = describe_error("obs", RuntimeError("OBS Virtual Camera device not found! Did you install OBS?"))
        e_uni = describe_error("unitycapture", RuntimeError("'unitycapture' backend: No camera registered. Did you install any camera?"))
        check("虚拟摄像头报错分类：被占用 → 提示停止 OBS 虚拟摄像机并给出 /live 方案",
              "被占用" in e_occ and "停止虚拟摄像机" in e_occ and "/live" in e_occ, e_occ[:60])
        check("虚拟摄像头报错分类：未安装驱动 → 提示安装 OBS Studio / UnityCapture",
              "未安装 OBS Virtual Camera" in e_mis and "未安装 UnityCapture" in e_uni, e_mis[:60])
        code, ct, console_body = http_raw("/")
        check("控制台虚拟摄像头卡片带「重新检测」按钮（占用解除后可立即重探）",
              code == 200 and b"btnVcamRetry" in console_body and "重新检测".encode("utf-8") in console_body, ct)
        r_rep = control({"action": "vcam_reprobe"})
        check("控制 API：vcam_reprobe 立即重探虚拟摄像头并返回可用性",
              r_rep.get("ok") is True and isinstance(r_rep.get("available"), bool), str(r_rep)[:90])
        code, ct, body = http_raw("/api/qr.svg?data=" + urllib.parse.quote("https://192.168.3.2:8765/phone"))
        check("GET /api/qr.svg 返回二维码 SVG", code == 200 and b"<svg" in body and ct.startswith("image/svg+xml"), ct)
        code, j = http_json("/nope")
        check("未知路径返回 404", code == 404 and ("raw" in j or j.get("ok") is False), str(j))
        # 同端口明文 HTTP（桌面窗口 / http://localhost 控制台用）：与 HTTPS 共用一套路由
        try:
            with urllib.request.urlopen("http://%s:%d/api/status" % (HOST, PORT), timeout=5) as r:
                plain_st = json.loads(r.read().decode("utf-8"))
            plain_ok = r.status == 200 and plain_st.get("vcam", {}).get("probed") is True
        except Exception as e:
            plain_ok = False
            plain_st = str(e)
        check("同端口明文 HTTP 也可访问（http://127.0.0.1:PORT/api/status）", plain_ok, str(plain_st)[:80])
        # 单实例：同端口再启动一次 run.py，应被拦下并复用已有实例（不抢端口/虚拟摄像头）
        try:
            r2 = subprocess.run(
                [sys.executable, "-u", "run.py", "--port", str(PORT), "--data-dir", DATA, "--no-browser", "--no-vcam"],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=20, env=env)
            out2 = r2.stdout.decode("utf-8", "replace")
            still_ok = http_json("/api/status", timeout=3)[0] == 200
            tail2 = [ln for ln in out2.strip().splitlines() if ln.strip()]
            check("重复启动被单实例逻辑拦截（提示已在运行、退出码 0、原服务不受影响）",
                  r2.returncode == 0 and "已在运行" in out2 and still_ok, (tail2[-1][:70] if tail2 else ""))
        except Exception as e:
            check("重复启动被单实例逻辑拦截（提示已在运行、退出码 0、原服务不受影响）", False, str(e)[:80])

        # ---------------------------------------------------------- 2. 手机推流
        print("== 2. 模拟手机推流 ==", flush=True)
        phone = FakePhone(url=WSS, fps=20, width=1280, height=720, name="FakePhone-A")
        phone.start()
        ok = wait_for(lambda: phone.connected.is_set() or phone.error, timeout=10)
        if not check("模拟手机 WebSocket 握手成功", ok and phone.connected.is_set(), phone.error or ""):
            return finish()
        ok = wait_for(lambda: (status()["phone"] or {}).get("streaming") is True, timeout=8)
        check("服务端识别手机并标记推流中", ok)
        st = status()
        ph, sm = st["phone"] or {}, st["stream"]
        check("手机信息正确（名称/设备/尺寸）", ph.get("name") == "FakePhone-A" and ph.get("width") == 1280 and ph.get("height") == 720,
              "%s %sx%s device=%s" % (ph.get("name"), ph.get("width"), ph.get("height"), ph.get("device")))
        ok = wait_for(lambda: 10 <= status()["stream"]["fps"] <= 26, timeout=6)
        sm = status()["stream"]
        check("实时帧率统计合理（10~26 fps）", ok, "fps=%.1f kbps=%s" % (sm["fps"], sm["kbps"]))
        check("服务端解析出帧尺寸 1280x720", (sm["width"], sm["height"]) == (1280, 720), "%sx%s" % (sm["width"], sm["height"]))
        ok = wait_for(lambda: ((status()["phone"] or {}).get("rtt_ms") or 9999) < 600, timeout=6)
        rtt = (status()["phone"] or {}).get("rtt_ms")
        check("服务端测得往返延迟 RTT（<600ms）", ok, "rtt=%sms" % rtt)

        # ---------------------------------------------------------- 3. 快照 / MJPEG
        print("== 3. 快照与 MJPEG 流 ==", flush=True)
        code, ct, jpg = http_raw("/snapshot.jpg")
        check("GET /snapshot.jpg 返回 JPEG 1280x720", code == 200 and jpg[:2] == b"\xff\xd8" and jpeg_size(jpg) == (1280, 720),
              "%s %s" % (ct, jpeg_size(jpg)))
        buf = read_mjpeg()
        frames = buf.count(b"Content-Type: image/jpeg")
        check("GET /stream.mjpeg 为 multipart MJPEG 流", b"multipart/x-mixed-replace" in buf and buf.count(b"--frame") >= 3,
              "收到 %d 帧 / %d 字节" % (frames, len(buf)))
        check("MJPEG 分片内含 JPEG 数据", b"\xff\xd8\xff" in buf)

        # ---------------------------------------------------------- 4. 设置下发
        print("== 4. 画面设置下发 ==", flush=True)
        r = control({"action": "settings", "mirror": True, "max_width": 854, "fps": 24, "quality": 0.7})
        check("POST settings 返回新配置", r.get("ok") and r["settings"]["max_width"] == 854 and r["settings"]["fps"] == 24
              and r["settings"]["quality"] == 0.7 and r["settings"]["mirror"] is True, str(r.get("settings")))
        ok = wait_for(lambda: (phone.last_config or {}).get("max_width") == 854 and (phone.last_config or {}).get("fps") == 24
                      and (phone.last_config or {}).get("mirror") is True and (phone.last_config or {}).get("quality") == 0.7, timeout=5)
        check("手机端收到 config 消息", ok, str(phone.last_config))
        ok = wait_for(lambda: (status()["stream"]["width"], status()["stream"]["height"]) == (854, 480), timeout=6)
        check("手机按配置缩放到 854x480 推流", ok, "%sx%s" % (status()["stream"]["width"], status()["stream"]["height"]))
        code, ct, jpg = http_raw("/snapshot.jpg")
        check("镜像快照尺寸随配置变为 854x480", jpeg_size(jpg) == (854, 480), str(jpeg_size(jpg)))
        check("帧率配置生效（新帧率接近 24）", wait_for(lambda: 16 <= status()["stream"]["fps"] <= 30, timeout=5),
              "fps=%.1f" % status()["stream"]["fps"])
        check("默认不旋转（settings.rotate=0）", status()["settings"].get("rotate") == 0, str(status()["settings"].get("rotate")))
        r = control({"action": "settings", "rotate": 180})
        ok = wait_for(lambda: (phone.last_config or {}).get("rotate") == 180, timeout=5)
        check("POST settings rotate=180 → 下发到手机 config", r.get("ok") and r["settings"]["rotate"] == 180 and ok, str(phone.last_config))
        r = control({"action": "settings", "rotate": 45})
        check("非法旋转角（45°）被归一化为 0", r.get("ok") and r["settings"]["rotate"] == 0, str(r["settings"].get("rotate")))
        control({"action": "settings", "rotate": 180})
        ok = wait_for(lambda: (status()["settings"].get("rotate") == 180), timeout=3)
        check("再设 rotate=180 生效（供持久化校验）", ok)

        # ---------------------------------------------------------- 4b. 人像美颜参数
        print("== 4b. 美颜参数与预设 ==", flush=True)
        from app import beauty as beauty_mod
        check("v1 旧美颜配置被识别为旧格式（读取时回到 2.0 默认）",
              beauty_mod.is_legacy({"smooth": 35, "clarity": 15}) and not beauty_mod.is_legacy(beauty_mod.default_beauty()))
        r = control({"action": "settings", "beauty": {"smooth": 60, "whiten": 40}})
        b = r["settings"]["beauty"]
        check("POST beauty 局部修改：合并并标记 preset=custom", r.get("ok") and b["smooth"] == 60 and b["whiten"] == 40
              and b["rosy"] == 12 and b["even"] == 30 and b["glow"] == 24 and b["denoise"] == 45
              and b["preset"] == "custom", str(b))
        ok = wait_for(lambda: ((phone.last_config or {}).get("beauty") or {}).get("smooth") == 60, timeout=4)
        check("美颜参数下发到手机端（config.beauty.smooth=60）", ok, str((phone.last_config or {}).get("beauty")))
        r = control({"action": "settings", "beauty_preset": "fair"})
        b = r["settings"]["beauty"]
        check("套用预设「白皙」：展开参数并标 preset=fair", b["preset"] == "fair" and b["whiten"] == 42 and b["filter"] == "cold"
              and b["on"] is True and b["smooth"] == 28 and b["even"] == 32 and b["glow"] == 26
              and b["denoise"] == 45 and b["clarity"] == 0 and b["sharpen"] == 0, str(b))
        r = control({"action": "settings", "beauty": {"smooth": 999, "contrast": -999, "even": 999, "filter": "bogus", "hacker": 1}})
        b = r["settings"]["beauty"]
        check("美颜越界值被钳制、非法滤镜与未知字段被忽略", b["smooth"] == 100 and b["contrast"] == -50 and b["even"] == 100
              and b["filter"] == "cold" and "hacker" not in b, str(b))
        r = control({"action": "settings", "beauty_on": False})
        check("关闭美颜：beauty.on=false", r["settings"]["beauty"]["on"] is False)
        ok = wait_for(lambda: ((phone.last_config or {}).get("beauty") or {}).get("on") is False, timeout=4)
        check("关闭美颜同步到手机端", ok)
        r = control({"action": "settings", "beauty_preset": "natural"})
        b = r["settings"]["beauty"]
        check("切回预设「自然」重新开启美颜（柔和档：匀肤30/柔光24/降噪45/清晰0/锐化0）",
              b["on"] is True and b["preset"] == "natural" and b["smooth"] == 30 and b["even"] == 30
              and b["glow"] == 24 and b["denoise"] == 45 and b["clarity"] == 0 and b["sharpen"] == 0
              and b["filter"] == "none", str(b))
        r = control({"action": "settings", "beauty_preset": "not-a-preset"})
        check("未知预设被忽略（保持原参数）", r["settings"]["beauty"]["preset"] == "natural")

        # ---------------------------------------------------------- 5. 拍照
        print("== 5. 拍照落盘 ==", flush=True)
        r = control({"action": "snapshot"})
        p = r.get("path", "")
        ok = r.get("ok") and os.path.exists(p) and os.path.getsize(p) > 5000 and open(p, "rb").read(2) == b"\xff\xd8"
        check("POST snapshot 保存 JPEG 到 captures/", ok, p)
        check("状态中记录最近快照路径", status()["last_snapshot"] == p)

        # ---------------------------------------------------------- 6. 录制 MP4
        print("== 6. 录制 MP4 ==", flush=True)
        dflt_dir = status()["settings"].get("record_dir", "")
        check("默认录制保存目录为系统「下载」文件夹", os.path.basename(dflt_dir.rstrip("\\/")).lower() == "downloads" and os.path.isdir(dflt_dir), dflt_dir)
        rec_custom = os.path.join(DATA, "my_rec")
        r = control({"action": "settings", "record_dir": rec_custom})
        check("POST settings record_dir → 自定义保存目录生效并创建", r.get("ok") and r["settings"]["record_dir"] == os.path.abspath(rec_custom)
              and os.path.isdir(rec_custom), str(r.get("settings", {}).get("record_dir")))
        r = control({"action": "settings", "record_dir": os.path.join(sf_probe := os.path.join(DATA, "settings.json"), "sub")})
        check("不可创建的录制目录被拒绝且不改变原设置", r.get("ok") is False and "录制目录" in (r.get("error") or "")
              and status()["settings"].get("record_dir") == os.path.abspath(rec_custom), str(r))
        r = control({"action": "record", "on": True})
        check("开始录制", r.get("ok") is True and r.get("path", "").endswith(".mp4"), str(r))
        rec_path = r.get("path", "")
        check("录制文件保存到自定义目录", os.path.dirname(rec_path) == os.path.abspath(rec_custom), rec_path)
        st0 = status()["recording"]
        check("开始录制时尚未收到音频（audio=False）", st0.get("audio") is False and st0.get("audio_bytes") == 0, str({k: st0.get(k) for k in ("audio", "audio_bytes")}))
        # 模拟手机在录制期间推送麦克风音频：PCA1 + WAV 容器分片（真实手机为 WebM/Opus，服务端按内容识别）
        wav = io.BytesIO()
        with wave.open(wav, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000)
            w.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * 440 * i / 48000))) for i in range(48000 * 2)))
        audio_bytes_all = wav.getvalue()

        def _send_audio():
            try:
                phone._ws.send_binary(b"PCA1")   # 空分片：应被忽略
                step = 6000
                for off in range(0, len(audio_bytes_all), step):
                    phone._ws.send_binary(b"PCA1" + audio_bytes_all[off:off + step])
                    time.sleep(0.04)
            except Exception as e:
                print("    [audio-sim] %s" % e, flush=True)
        th = threading.Thread(target=_send_audio, daemon=True)
        th.start()
        time.sleep(2.2)
        st1 = status()["recording"]
        check("录制中状态 active=True", st1["active"] is True, "elapsed=%ss" % st1["elapsed_s"])
        check("录制期间收到手机音频分片（audio=True, bytes>0）", st1.get("audio") is True and st1.get("audio_bytes", 0) > 10000,
              "audio=%s bytes=%s" % (st1.get("audio"), st1.get("audio_bytes")))
        th.join(timeout=3)
        r = control({"action": "record", "on": False})
        check("停止录制并返回文件", r.get("ok") and os.path.exists(rec_path) and os.path.getsize(rec_path) > 10000,
              "%s bytes=%s" % (rec_path, os.path.getsize(rec_path) if os.path.exists(rec_path) else 0))
        check("停止录制返回含声音（audio=True）且无警告", r.get("ok") and r.get("audio") is True and not r.get("warning"), str({k: r.get(k) for k in ("ok", "audio", "warning")}))
        leftovers = [f for f in os.listdir(rec_custom) if f.endswith(".audio.webm") or f.endswith(".mux.mp4")]
        check("录制结束后清理临时音频/合成文件", leftovers == [], str(leftovers))
        ffprobe = shutil.which("ffprobe")
        if ffprobe and os.path.exists(rec_path):
            pr = subprocess.run([ffprobe, "-v", "error",
                                 "-show_entries", "stream=codec_type,codec_name,width,height:format=duration", "-of", "json", rec_path],
                                capture_output=True, text=True)
            info = json.loads(pr.stdout or "{}")
            streams = info.get("streams") or []
            v0 = next((x for x in streams if x.get("codec_type") == "video"), {})
            a0 = next((x for x in streams if x.get("codec_type") == "audio"), {})
            dur = float((info.get("format") or {}).get("duration") or 0)
            check("ffprobe 校验：H.264 / 854x480 / 时长约 2s", v0.get("codec_name") == "h264" and v0.get("width") == 854
                  and v0.get("height") == 480 and 0.8 <= dur <= 4.5,
                  "codec=%s %sx%s duration=%.2fs" % (v0.get("codec_name"), v0.get("width"), v0.get("height"), dur))
            check("ffprobe 校验：含 AAC 音轨（手机麦克风已合入 MP4）", a0.get("codec_name") == "aac",
                  "audio=%s streams=%s" % (a0.get("codec_name"), [x.get("codec_type") + ":" + str(x.get("codec_name")) for x in streams]))
        else:
            check("ffprobe 校验录制文件", False, "ffprobe 不可用或文件缺失")

        # 无声录制回退：不发音频分片时保持静音视频
        r = control({"action": "record", "on": True})
        time.sleep(1.2)
        check("无音频录制中 audio=False", status()["recording"].get("audio") is False, str(status()["recording"].get("audio")))
        r2 = control({"action": "record", "on": False})
        rec2 = r2.get("path", "")
        check("无音频录制仍成功且 audio=False", r2.get("ok") and r2.get("audio") is False and os.path.exists(rec2) and os.path.getsize(rec2) > 5000,
              "%s audio=%s" % (rec2, r2.get("audio")))
        if ffprobe and rec2 and os.path.exists(rec2):
            pr = subprocess.run([ffprobe, "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", rec2],
                                capture_output=True, text=True)
            kinds = [x.get("codec_type") for x in (json.loads(pr.stdout or "{}").get("streams") or [])]
            check("无音频录制文件不含音轨", kinds == ["video"], str(kinds))

        r = control({"action": "settings", "record_dir": ""})
        check("清空 record_dir → 恢复默认下载文件夹", r.get("ok") and os.path.basename(r["settings"]["record_dir"].rstrip("\\/")).lower() == "downloads",
              str(r.get("settings", {}).get("record_dir")))
        # 恢复默认设置
        control({"action": "settings", "mirror": False, "max_width": 1280, "fps": 20, "quality": 0.8})
        ok = wait_for(lambda: status()["stream"]["width"] == 1280, timeout=6)
        check("恢复默认设置后回到 1280 宽推流", ok, "%sx%s" % (status()["stream"]["width"], status()["stream"]["height"]))

        # ---------------------------------------------------------- 7. 虚拟摄像头
        print("== 7. 虚拟摄像头输出 ==", flush=True)
        v = status()["vcam"]
        check("虚拟摄像头驱动可用", v["available"] is True, "%s (%s)" % (v.get("device"), v.get("backend")))
        if v["available"]:
            ok = wait_for(lambda: status()["vcam"]["active"] and status()["vcam"]["frames_sent"] > 5, timeout=10)
            fs = status()["vcam"]["frames_sent"]
            check("虚拟摄像头已打开并持续送帧", ok, "frames_sent=%s err=%s" % (fs, status()["vcam"]["error"]))
            cap = os.path.join(DATA, "vcam_capture.png")
            pr = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "dshow",
                                 "-i", "video=%s" % v["device"], "-frames:v", "1", "-update", "1", cap],
                                capture_output=True, text=True, timeout=30)
            if check("ffmpeg 能从系统虚拟摄像头采集到一帧", pr.returncode == 0 and os.path.exists(cap),
                     (pr.stderr or "").strip()[-300:]):
                from PIL import Image
                im = Image.open(cap).convert("RGB")
                w, h = im.size
                raw = im.resize((64, 36)).tobytes()
                px = [(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 3)]
                mean = sum(sum(p) for p in px) / (len(px) * 3.0)
                teal = sum(1 for (R, G, B) in px if G > 150 and R < 130 and G - R > 60)
                check("采集帧即手机画面（非黑屏，含测试色条）", mean > 12 and teal >= 3, "mean=%.1f teal_px=%d" % (mean, teal))
                check("虚拟摄像头输出尺寸 1280x720", (w, h) == (1280, 720), "%dx%d" % (w, h))
            r = control({"action": "vcam", "on": False})
            ok = wait_for(lambda: status()["vcam"]["active"] is False and status()["vcam"]["enabled"] is False, timeout=5)
            check("关闭虚拟摄像头后设备释放", r.get("ok") and ok)
            r = control({"action": "vcam", "on": True})
            ok = wait_for(lambda: status()["vcam"]["active"] is True, timeout=8)
            check("重新开启虚拟摄像头恢复输出", r.get("ok") and ok)

            # ---- 竖屏虚拟摄像头（视频号/抖音竖屏直播）----
            r = control({"action": "settings", "vcam_mode": "portrait"})
            check("POST settings vcam_mode=portrait → 目标尺寸 720×1280", r.get("ok") and r["settings"]["vcam_mode"] == "portrait"
                  and status()["vcam"]["target_size"] == [720, 1280], str(status()["vcam"].get("target_size")))
            ok = wait_for(lambda: status()["vcam"]["active"] and status()["vcam"]["active_size"] == [720, 1280]
                          and status()["vcam"]["frames_sent"] > 5, timeout=14)
            check("竖屏模式：设备按 720×1280 重新打开并送帧", ok,
                  "active_size=%s frames=%s err=%s" % (status()["vcam"]["active_size"], status()["vcam"]["frames_sent"], status()["vcam"]["error"]))
            cap2 = os.path.join(DATA, "vcam_capture_portrait.png")
            pr = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "dshow",
                                 "-i", "video=%s" % v["device"], "-frames:v", "1", "-update", "1", cap2],
                                capture_output=True, text=True, timeout=30)
            if check("竖屏模式：ffmpeg 从系统虚拟摄像头采集到一帧", pr.returncode == 0 and os.path.exists(cap2),
                     (pr.stderr or "").strip()[-300:]):
                from PIL import Image
                im2 = Image.open(cap2).convert("RGB")
                lums = list(im2.resize((9, 16)).convert("L").getdata())
                check("竖屏输出尺寸 720×1280 且非黑屏", im2.size == (720, 1280) and sum(lums) / len(lums) > 12,
                      "%s mean=%.1f" % (im2.size, sum(lums) / len(lums)))
            r = control({"action": "settings", "vcam_mode": "landscape"})
            ok = wait_for(lambda: status()["vcam"]["active"] and status()["vcam"]["active_size"] == [1280, 720], timeout=12)
            check("切回横屏 1280×720 成功", r.get("ok") and ok, str(status()["vcam"].get("active_size")))

        # ---------------------------------------------------------- 8. 双手机（主/副机切换）
        print("== 8. 多手机主/副机与切换 ==", flush=True)
        phone2 = FakePhone(url=WSS, fps=20, width=960, height=540, name="FakePhone-B")
        phone2.start()
        ok = wait_for(lambda: phone2.connected.is_set() and (status()["phone"] or {}).get("name") == "FakePhone-B", timeout=8)
        check("第二部手机接入后成为当前活动手机", ok and phone2.connected.is_set(), str((status()["phone"] or {}).get("name")))
        check("旧手机不被替换、降为副机（仍在线）", wait_for(lambda: (status().get("second_phone") or {}).get("name") == phone.phone_name and phone.is_alive(), timeout=4),
              "second=%s alive=%s" % ((status().get("second_phone") or {}).get("name"), phone.is_alive()))
        r = control({"action": "switch_phone", "name": phone.phone_name})
        ok = wait_for(lambda: (status()["phone"] or {}).get("name") == phone.phone_name, timeout=5)
        check("switch_phone 切回旧手机为主画面", r.get("ok") and ok, str(r))
        r = control({"action": "switch_phone", "name": "FakePhone-B"})
        ok = wait_for(lambda: (status()["phone"] or {}).get("name") == "FakePhone-B", timeout=5)
        check("switch_phone 切换副机为主画面", r.get("ok") and ok, str(r))
        ok = wait_for(lambda: status()["stream"]["width"] == 960, timeout=5)
        check("切换后新手机画面（960x540）接管推流", ok, "%sx%s" % (status()["stream"]["width"], status()["stream"]["height"]))
        phone2.stop_event.set()
        phone2.join(timeout=2)
        ok = wait_for(lambda: (status()["phone"] or {}).get("name") == phone.phone_name and status().get("second_phone") is None, timeout=6)
        check("主会话断开后副机自动升为主、副机位清理", ok)

        # ---------------------------------------------------------- 8.5 H.264 硬编推流（PCV1 → ffmpeg 解码）
        print("== 8.5 H.264 硬编推流接入 ==", flush=True)
        if not shutil.which("ffmpeg"):
            check("H.264 硬编推流：环境缺少 ffmpeg，无法验证", False, "ffmpeg 不在 PATH")
        else:
            hw = None
            stop_rx = threading.Event()
            stop_tx = threading.Event()
            try:
                hw = _ws_connect_plain(PORT)
                hw.send_json({"type": "hello", "name": "H264Phone", "w": 720, "h": 1280, "fps": 30, "device": "h264 fake"})

                def _hrx():
                    while not stop_rx.is_set():
                        m = hw.recv(0.05)
                        if m is None:
                            continue
                        op, payload = m
                        if op == 0x1:
                            try:
                                d = json.loads(payload.decode("utf-8"))
                            except Exception:
                                continue
                            if d.get("type") == "ping":
                                hw.send_json({"type": "pong", "t": d.get("t")})
                        elif op == 0x8:
                            break

                threading.Thread(target=_hrx, daemon=True).start()
                # 预生成 12s Annex-B 样本，按「访问单元」切成 PCV1 分片（一条消息 = 一帧；仅 IDR/SPS 块带关键帧标志，
                # 帧内字节完整），再按 30fps 实时节奏发送——与真实手机 WebCodecs 硬编发出的二进制帧格式一致
                h264_file = os.path.join(DATA, "h264_sample.h264")
                subprocess.run(
                    ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                     "-i", "testsrc2=size=720x1280:rate=30", "-t", "12", "-c:v", "libx264",
                     "-preset", "veryfast", "-tune", "zerolatency", "-threads", "1", "-profile:v", "main",
                     "-g", "30", "-bf", "0", "-pix_fmt", "yuv420p", "-b:v", "2500000", "-f", "h264", h264_file],
                    check=True, timeout=90)
                aus = _annexb_chunks(open(h264_file, "rb").read())
                # 从「第二段 GOP 的中途」开始发（首批分片是 P 帧残帧）：验证 PC 端丢弃残帧、等到带 SPS/PPS 的
                # 关键帧后能正常同步解码（修复前 ffmpeg 会卡死在 non-existing PPS，永久解不出帧）
                kidx = [i for i, (k, _) in enumerate(aus) if k]
                start_i = kidx[1] - 20 if len(kidx) > 1 and kidx[1] > 20 else 0
                send_aus = aus[start_i:]

                def _htx():
                    period = 12.0 / max(1, len(aus))
                    nxt = time.time()
                    for is_key, au in send_aus:
                        if stop_tx.is_set():
                            break
                        try:
                            hw.send_binary(b"PCV1" + (b"\x01" if is_key else b"\x00") + au)
                        except Exception:
                            break
                        nxt += period
                        d = nxt - time.time()
                        if d > 0:
                            time.sleep(d)

                threading.Thread(target=_htx, daemon=True).start()
                ok = wait_for(lambda: (status()["phone"] or {}).get("name") == "H264Phone"
                              and status()["stream"].get("codec") == "h264" and status()["stream"]["fps"] >= 18, timeout=12)
                sm = status()["stream"]
                check("H.264 分片（PCV1）从 GOP 中途接入（先残帧后关键帧）仍能同步解码：codec=h264、帧率≥18", ok,
                      "fps=%.1f kbps=%s codec=%s" % (sm["fps"], sm["kbps"], sm.get("codec")))
                check("H.264 模式下码率按手机上传字节统计且画面 720×1280（不再把 PC 端中间 JPEG 算成码率）",
                      sm["width"] == 720 and sm["height"] == 1280 and 300 <= sm["kbps"] <= 6000,
                      "kbps=%s %sx%s" % (sm["kbps"], sm["width"], sm["height"]))
                code, ct, snap = http_raw("/snapshot.jpg")
                check("H.264 解码出的帧可正常快照（合法 JPEG 720×1280）",
                      code == 200 and snap[:2] == b"\xff\xd8" and jpeg_size(snap) == (720, 1280),
                      "%s %s" % (code, jpeg_size(snap)))

                # ---- 8.5b 录制直存（2.7.0）：H.264 推流期间录制走 -c:v copy，不转码 ----
                control({"action": "settings", "record_dir": rec_custom})     # 写入测试目录，不碰真实「下载」
                r_h = control({"action": "record", "on": True})
                rec_h = r_h.get("path", "")
                check("H.264 推流期间开始录制 → 直存模式（mode=h264，不转码）",
                      r_h.get("ok") is True and r_h.get("mode") == "h264" and status()["recording"].get("mode") == "h264", str(r_h))
                time.sleep(2.0)
                st_h = status()["recording"]
                check("H.264 直存录制中：active=True、mode=h264",
                      st_h.get("active") is True and st_h.get("mode") == "h264",
                      str({k: st_h.get(k) for k in ("active", "mode")}))
                r_h2 = control({"action": "record", "on": False})
                rec_h = r_h2.get("path") or rec_h
                h_size = os.path.getsize(rec_h) if rec_h and os.path.exists(rec_h) else 0
                check("H.264 直存录制停止并成片（保存到录制目录、>10KB、无警告、mode=h264）",
                      r_h2.get("ok") and os.path.dirname(rec_h) == os.path.abspath(rec_custom) and h_size > 10000
                      and not r_h2.get("warning") and r_h2.get("mode") == "h264",
                      "%s bytes=%s warn=%s" % (rec_h, h_size, r_h2.get("warning")))
                if ffprobe and rec_h and os.path.exists(rec_h):
                    pr = subprocess.run([ffprobe, "-v", "error",
                                         "-show_entries", "stream=codec_type,codec_name,width,height:format=duration",
                                         "-of", "json", rec_h], capture_output=True, text=True)
                    info = json.loads(pr.stdout or "{}")
                    v0 = next((x for x in (info.get("streams") or []) if x.get("codec_type") == "video"), {})
                    a0 = next((x for x in (info.get("streams") or []) if x.get("codec_type") == "audio"), {})
                    dur = float((info.get("format") or {}).get("duration") or 0)
                    check("ffprobe 校验 H.264 直存成片：h264 / 720×1280 / 时长约 2s / 无音轨",
                          v0.get("codec_name") == "h264" and v0.get("width") == 720 and v0.get("height") == 1280
                          and 0.5 <= dur <= 4.0 and not a0,
                          "codec=%s %sx%s dur=%.2fs audio=%s" % (v0.get("codec_name"), v0.get("width"), v0.get("height"), dur, a0.get("codec_name")))
                control({"action": "settings", "record_dir": ""})             # 还原为默认目录，保持后续断言口径

                vc = status()["vcam"]
                if vc.get("available"):
                    r0 = vc.get("raw_frames") or 0
                    okr = wait_for(lambda: (status()["vcam"].get("raw_frames") or 0) > r0 + 2, timeout=8)
                    vc2 = status()["vcam"]
                    check("H.264 直通帧接入虚拟摄像头：raw_frames 递增（ffmpeg 直接输出 RGB，去掉 PIL 解码+缩放）",
                          okr, "raw_frames=%s(前 %s) frames_sent=%s err=%s"
                          % (vc2.get("raw_frames"), r0, vc2.get("frames_sent"), vc2.get("error")))
                    j0 = vc2.get("jpeg_frames") or 0
                    r1 = vc2.get("raw_frames") or 0
                    time.sleep(1.2)
                    vc3 = status()["vcam"]
                    check("直通管线在线时不回落 JPEG 路径（jpeg_frames 不增长，避免每帧多一次 PIL 解码+缩放）",
                          (vc3.get("jpeg_frames") or 0) == j0 and (vc3.get("raw_frames") or 0) > r1 + 5,
                          "jpeg_frames %s→%s raw_frames %s→%s" % (j0, vc3.get("jpeg_frames"), r1, vc3.get("raw_frames")))
            except Exception as e:
                check("H.264 硬编推流接入完成", False, str(e)[:80])
            finally:
                stop_rx.set()
                stop_tx.set()
                try:
                    if hw is not None:
                        hw.sock.close()
                except Exception:
                    pass
                wait_for(lambda: status()["phone"] is None, timeout=5)

        # ---------------------------------------------------------- 9. 异常输入
        print("== 9. 异常输入 ==", flush=True)
        code, j = http_json("/api/control", {"action": "nope"})
        check("未知控制动作返回 400 + 错误信息", code == 400 and j.get("ok") is False, str(j))
        r = control({"action": "vcam", "on": True})
        check("虚拟摄像头仍可正常开关（服务稳定）", r.get("ok") is True)
        r = control({"action": "settings", "fps": 24, "max_width": 854, "beauty_preset": "fair", "vcam_mode": "portrait"})
        check("重启前写入非默认设置（供持久化校验）", r.get("ok") is True and r["settings"]["vcam_mode"] == "portrait")
        sf = os.path.join(DATA, "settings.json")
        saved = {}
        try:
            with open(sf, encoding="utf-8") as f:
                saved = json.load(f)
        except Exception:
            pass
        check("设置实时落盘到 data/settings.json", saved.get("vcam_mode") == "portrait" and saved.get("max_width") == 854
              and saved.get("beauty", {}).get("preset") == "fair", sf)
        check("settings.json 记录录制保存目录", os.path.basename(str(saved.get("record_dir", "")).rstrip("\\/")).lower() == "downloads",
              str(saved.get("record_dir")))
        check("服务进程全程存活", srv.poll() is None)
    finally:
        for p in (phone, phone2):
            if p is not None:
                p.stop_event.set()
                try:
                    p.join(timeout=1.5)
                except Exception:
                    pass
        try:
            srv.terminate()
            srv.wait(timeout=5)
        except Exception:
            try:
                srv.kill()
            except Exception:
                pass
    restart_check()
    return finish()


def restart_check():
    """重启服务（同一数据目录）验证设置从 settings.json 恢复。"""
    print("== 10. 重启后设置恢复 ==", flush=True)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    srv2 = subprocess.Popen(
        [sys.executable, "-u", "run.py", "--port", str(PORT), "--data-dir", DATA, "--no-browser"],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
    )
    try:
        ok = wait_for(lambda: http_json("/api/status", timeout=2)[0] == 200, timeout=25)
        st = status() if ok else {}
        s = st.get("settings") or {}
        b = s.get("beauty") or {}
        check("重启后恢复上次设置（fps=24 / max_width=854 / 美颜 fair / 旋转180° / 竖屏模式）",
              ok and s.get("fps") == 24 and s.get("max_width") == 854 and b.get("preset") == "fair"
              and b.get("whiten") == 42 and b.get("even") == 32 and b.get("denoise") == 45
              and b.get("filter") == "cold" and s.get("rotate") == 180 and s.get("vcam_mode") == "portrait"
              and os.path.basename(str(s.get("record_dir", "")).rstrip("\\/")).lower() == "downloads",
              json.dumps(s, ensure_ascii=False))
        v = st.get("vcam") or {}
        check("重启后虚拟摄像头按保存的竖屏模式就绪", v.get("available") is True and v.get("target_size") == [720, 1280],
              str(v.get("target_size")))
    finally:
        try:
            srv2.terminate()
            srv2.wait(timeout=5)
        except Exception:
            try:
                srv2.kill()
            except Exception:
                pass


def finish():
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = [(n, d) for n, ok, d in RESULTS if not ok]
    print("\n================ 测试汇总：%d 通过 / %d 失败 ================" % (passed, len(failed)), flush=True)
    for n, d in failed:
        print("  FAIL: %s  %s" % (n, d), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
