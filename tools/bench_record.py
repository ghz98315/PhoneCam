#!/usr/bin/env python3
"""录制链路基准对比：旧（JPEG → libx264 转码） vs 新（H.264 原始流直存，-c:v copy）。

用法：python tools/bench_record.py [帧数，默认 240]
做法：用 ffmpeg 生成 720×1280@30 的 H.264 样本（模拟手机硬编流）：
  · 旧链路：先用 ffmpeg 把样本解成 JPEG 帧（真实链路里 MJPEG 管线本来就产出 JPEG，不计入录制成本），
    再逐帧喂给 `ffmpeg -f image2pipe -vcodec mjpeg -c:v libx264 -preset ultrafast -crf 20`（= 2.6.0 及之前的录制路径）；
  · 新链路：把 H.264 原始字节按 4KB 分片喂给 `ffmpeg -f h264 -i pipe:0 -c:v copy`（= 2.7.0 的直存路径）。
两条链路都用 ffmpeg `-benchmark` 读取 ffmpeg 进程本身的 utime+stime，比较每帧 CPU、可实时承载的余量与成片体积。
"""
import os
import re
import subprocess
import sys
import tempfile
import time

BENCH_RE = re.compile(r"bench:\s*utime=([0-9.]+)s\s+stime=([0-9.]+)s\s+rtime=([0-9.]+)s")


def gen_sample(path, frames):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=30",
         "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast",
         "-profile:v", "main", "-g", "30", "-bf", "0", "-pix_fmt", "yuv420p",
         "-b:v", "2500000", "-f", "h264", path], check=True)
    return open(path, "rb").read()


def split_mjpeg(payload, want):
    """把 H.264 样本解成 JPEG 帧列表（与 H264Ingest 的 MJPEG 管线参数一致）。"""
    p = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "h264", "-i", "pipe:0",
         "-an", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4", "-threads", "2", "pipe:1"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    import threading

    def writer():
        p.stdin.write(payload)
        p.stdin.close()

    threading.Thread(target=writer, daemon=True).start()
    out = p.stdout
    buf = bytearray()
    frames = []
    while len(frames) < want:
        chunk = out.read(1 << 16)
        if not chunk:
            break
        buf.extend(chunk)
        while len(frames) < want:
            i = buf.find(b"\xff\xd8")
            if i < 0:
                if len(buf) > 2:
                    del buf[:-1]
                break
            j = buf.find(b"\xff\xd9", i + 2)
            if j < 0:
                if i > 0:
                    del buf[:i]
                break
            frames.append(bytes(buf[i:j + 2]))
            del buf[:j + 2]
    try:
        p.kill()
    except Exception:
        pass
    return frames


def run_ffmpeg(cmd, chunks):
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE, bufsize=0)
    t0 = time.perf_counter()
    for c in chunks:
        p.stdin.write(c)
    p.stdin.close()
    err = p.stderr.read().decode("utf-8", "replace")
    rc = p.wait(timeout=120)
    dt = time.perf_counter() - t0
    m = BENCH_RE.search(err)
    cpu = (float(m.group(1)) + float(m.group(2))) if m else 0.0
    if rc != 0:
        raise RuntimeError("ffmpeg 失败 rc=%s：%s" % (rc, err.strip()[-300:]))
    return dt, cpu


def main():
    frames = int(sys.argv[1]) if len(sys.argv) > 1 else 240
    tmp = tempfile.mkdtemp(prefix="phonecam_bench_rec_")
    try:
        # 多编 15 帧，给两条链路都留够帧数
        payload = gen_sample(os.path.join(tmp, "sample.h264"), frames + 15)
        jpegs = split_mjpeg(payload, frames)
        n = len(jpegs)
        print("样本：720×1280@30  H.264  %.1f KB / %d 帧；JPEG 帧均 %.1f KB" % (
            len(payload) / 1024.0, n, sum(len(x) for x in jpegs) / max(1, n) / 1024.0), flush=True)

        common_tail = ["-an", "-movflags", "+faststart"]

        out_old = os.path.join(tmp, "old.mp4")
        cmd_old = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-benchmark", "-y",
                   "-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", "30", "-i", "pipe:0",
                   "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p"] + common_tail + [out_old]
        dt_old, cpu_old = run_ffmpeg(cmd_old, jpegs)

        out_new = os.path.join(tmp, "new.mp4")
        cmd_new = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-benchmark", "-y",
                   "-f", "h264", "-framerate", "30", "-i", "pipe:0", "-c:v", "copy"] + common_tail + [out_new]
        chunks = [payload[i:i + 4096] for i in range(0, len(payload), 4096)]
        # copy 路径 CPU 常低于一次 tick（Windows 约 15.6ms）：重复 5 遍累计，取平均值
        reps = 5
        cpu_sum = dt_sum = 0.0
        for _ in range(reps):
            dt2, cpu2 = run_ffmpeg(cmd_new, chunks)
            cpu_sum += cpu2
            dt_sum += dt2

        print("—— 录制增量成本（不含共用的 MJPEG 解码）——", flush=True)
        size_old = os.path.getsize(out_old) if os.path.exists(out_old) else 0
        per_old = cpu_old / max(1, n) * 1000.0
        fps_old = (n / cpu_old) if cpu_old > 0 else 0.0
        print("  %-24s 帧 %d  wall %5.2fs  CPU 合计 %5.2fs  %6.2f ms/帧  单核可承载 %6.0f fps  成片 %.2f MB" % (
            "旧：JPEG → libx264 转码", n, dt_old, cpu_old, per_old, fps_old, size_old / 1048576.0), flush=True)
        size_new = os.path.getsize(out_new) if os.path.exists(out_new) else 0
        if cpu_sum > 0:
            per_new = cpu_sum / (n * reps) * 1000.0
            fps_new = (n * reps / cpu_sum)
            print("  %-24s 帧 %d×%d  wall %5.2fs  CPU 合计 %5.3fs  %6.2f ms/帧  单核可承载 %6.0f fps  成片 %.2f MB" % (
                "新：H.264 直存（copy）", n, reps, dt_sum, cpu_sum, per_new, fps_new, size_new / 1048576.0), flush=True)
            print("  → 每帧 CPU 降低 %.1f ms（%.0f×），单核可承载 %.0f fps → %.0f fps；成片 %.2f MB → %.2f MB" % (
                per_old - per_new, per_old / per_new, fps_old, fps_new, size_old / 1048576.0, size_new / 1048576.0), flush=True)
        else:
            print("  %-24s 帧 %d×%d  wall %5.2fs  CPU 合计 <0.016s（低于计时粒度，可忽略）  成片 %.2f MB" % (
                "新：H.264 直存（copy）", n, reps, dt_sum, size_new / 1048576.0), flush=True)
    finally:
        try:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass


if __name__ == "__main__":
    main()
