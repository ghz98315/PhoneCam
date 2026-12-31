#!/usr/bin/env python3
"""真机在线性能与录制采样（只读状态 + 可选一次录制，不改设置以外的用户数据）。

用法：
    python tools\\measure_live.py                 # 采样 10s，并录制 5s（H.264 直存 + 手机声音）
    python tools\\measure_live.py --seconds 12 --record-sec 6
    python tools\\measure_live.py --no-record     # 只采样帧率/CPU，不录制

说明：
- 采样期间读取 /api/status 与 Windows 进程 CPU 时间（PhoneCam.exe + ffmpeg.exe），
  输出真机 codec / fps / kbps / 虚拟摄像头 raw_frames / jpeg_frames / frames_sent 与 CPU 增量。
- 录制使用独立目录 data/_live_rec，结束后恢复原 settings.record_dir；不写入「下载」目录。
"""
import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WATCH = {"phonecam.exe", "ffmpeg.exe"}


def get_json(base, path, data=None, timeout=5):
    body = None if data is None else json.dumps(data).encode("utf-8")
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(base + path, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def cpu_snapshot():
    """返回 {pid: (name, cpu_seconds)}，Windows GetProcessTimes 纯 ctypes 实现。"""
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.c_void_p] * 4

    class FT(ctypes.Structure):
        _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]

    out = {}
    raw = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True).stdout
    try:
        text = raw.decode("gbk", "replace")
    except Exception:
        text = raw.decode("utf-8", "replace")
    for line in text.splitlines():
        parts = [p.strip().strip('"') for p in line.split('","')]
        if len(parts) < 2:
            continue
        name, pid = parts[0].lower(), parts[1]
        if name not in WATCH or not pid.isdigit():
            continue
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            continue
        c, e, kr, ur = FT(), FT(), FT(), FT()
        ok = k32.GetProcessTimes(ctypes.c_void_p(h), ctypes.byref(c), ctypes.byref(e),
                                 ctypes.byref(kr), ctypes.byref(ur))
        k32.CloseHandle(ctypes.c_void_p(h))
        if ok:
            ticks = (kr.hi << 32 | kr.lo) + (ur.hi << 32 | ur.lo)
            out[int(pid)] = (name, ticks / 1e7)
    return out


def cpu_delta(before, after, wall):
    rows = []
    for pid, (name, t1) in after.items():
        t0 = before.get(pid, (name, t1))[1]
        d = max(0.0, t1 - t0)
        if d > 0.02:
            rows.append((pid, name, d, d / max(0.01, wall) * 100))
    return sorted(rows, key=lambda x: -x[2])


def ffprobe(path):
    pr = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                         "stream=codec_type,codec_name,width,height,nb_frames:format=duration,size",
                         "-of", "json", path], capture_output=True, text=True)
    return json.loads(pr.stdout or "{}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--record-sec", type=float, default=5.0)
    ap.add_argument("--no-record", action="store_true")
    args = ap.parse_args()
    base = "http://127.0.0.1:%d" % args.port
    st0 = get_json(base, "/api/status")
    p0 = st0.get("phone") or {}
    if not p0:
        print("未检测到手机连接，请先在手机端打开 PhoneCam 并确认 codec=h264", flush=True)
        return 2
    print("起始状态：version=%s phone=%s codec=%s stream=%sx%s" % (
        st0.get("version"), p0.get("name"), st0.get("codec"),
        st0["stream"]["width"], st0["stream"]["height"]), flush=True)

    cpu0 = cpu_snapshot()
    s0 = st0["stream"]
    v0 = st0["vcam"]
    fps_list, kbps_list = [], []
    t0 = time.time()
    while time.time() - t0 < args.seconds:
        time.sleep(0.5)
        s = get_json(base, "/api/status")
        if s.get("phone"):
            fps_list.append(s["stream"]["fps"])
            kbps_list.append(s["stream"]["kbps"])
    wall = time.time() - t0
    st1 = get_json(base, "/api/status")
    cpu1 = cpu_snapshot()
    s1, v1, p1 = st1["stream"], st1["vcam"], st1.get("phone") or {}
    avg = lambda xs: sum(xs) / len(xs) if xs else 0.0
    print("\n== 画面链路采样（%.1f s）==" % wall)
    print("phone: codec=%s fps=%s kbps=%s" % (p1.get("codec"), p1.get("phone_fps"), p1.get("phone_kbps")))
    print("stream: fps 均值 %.1f（区间 %.1f-%.1f），kbps 均值 %.1f" % (
        avg(fps_list), min(fps_list or [0]), max(fps_list or [0]), avg(kbps_list)))
    print("vcam: size=%s raw_frames %s→%s (%.1f fps) jpeg_frames %s→%s frames_sent %s→%s (%.1f fps)" % (
        v1.get("active_size"), v0.get("raw_frames"), v1.get("raw_frames"),
        ((v1.get("raw_frames") or 0) - (v0.get("raw_frames") or 0)) / wall,
        v0.get("jpeg_frames"), v1.get("jpeg_frames"),
        v0.get("frames_sent"), v1.get("frames_sent"),
        ((v1.get("frames_sent") or 0) - (v0.get("frames_sent") or 0)) / wall))
    print("CPU 增量（%.1f s 窗口）：" % wall)
    for pid, name, d, pct in cpu_delta(cpu0, cpu1, wall):
        print("  %-14s pid=%-6d +%.2fs (%.0f%% 单核)" % (name, pid, d, pct))
    total_cpu = sum(d for _, _, d, _ in cpu_delta(cpu0, cpu1, wall))
    print("  合计 +%.2fs（%.0f%% 单核）" % (total_cpu, total_cpu / wall * 100))

    if args.no_record:
        return 0

    # ---- 真机录制：H.264 直存 + 手机麦克风声音（写独立目录，结束后还原设置）
    orig_dir = st1["settings"].get("record_dir", "")
    rec_dir = os.path.join(ROOT, "data", "_live_rec")
    os.makedirs(rec_dir, exist_ok=True)
    try:
        get_json(base, "/api/control", {"action": "settings", "record_dir": rec_dir})
        r0 = get_json(base, "/api/control", {"action": "record", "on": True})
        print("\n== 真机录制（%.1f s）==" % args.record_sec)
        print("开始：mode=%s fps=%s path=%s" % (r0.get("mode"), r0.get("fps"), r0.get("path")))
        time.sleep(args.record_sec)
        mid = get_json(base, "/api/status")["recording"]
        print("录制中：mode=%s audio=%s audio_bytes=%s" % (mid.get("mode"), mid.get("audio"), mid.get("audio_bytes")))
        r1 = get_json(base, "/api/control", {"action": "record", "on": False})
        print("结束：mode=%s size=%s audio=%s warning=%s" % (
            r1.get("mode"), r1.get("size"), r1.get("audio"), r1.get("warning")))
        path = r1.get("path")
        if path and os.path.exists(path):
            info = ffprobe(path)
            v = next((x for x in (info.get("streams") or []) if x.get("codec_type") == "video"), {})
            a = next((x for x in (info.get("streams") or []) if x.get("codec_type") == "audio"), {})
            print("ffprobe：%s %sx%s frames=%s dur=%ss audio=%s size=%s B" % (
                v.get("codec_name"), v.get("width"), v.get("height"), v.get("nb_frames"),
                (info.get("format") or {}).get("duration"), a.get("codec_name"),
                (info.get("format") or {}).get("size")))
    finally:
        get_json(base, "/api/control", {"action": "settings", "record_dir": orig_dir})
    return 0


if __name__ == "__main__":
    sys.exit(main())
