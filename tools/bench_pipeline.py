#!/usr/bin/env python3
"""虚拟摄像头数据通路基准对比：旧（H.264→MJPEG→PIL 解码+缩放）、新（H.264→ffmpeg 直通 RGB）。

用法：python tools/bench_pipeline.py [目标尺寸 如 1080x1920] [帧数]
做法：用 ffmpeg 生成一段 720×1280@30 的 H.264 样本，分别喂给两条管线，
      统计「端到端吞吐(fps)」与「Python 侧 CPU 毫秒/帧」，不依赖任何真实虚拟摄像头设备。
"""
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import h264in  # noqa: E402
from app.vcam import _fit_letterbox  # noqa: E402


class StubHub:
    """RawFeed 只需要 publish_raw 回调。"""

    def __init__(self):
        self.q = queue.Queue()
        self.frames = 0

    def publish_raw(self, data, w, h, session=None):
        try:
            self.q.put_nowait((data, w, h))
        except queue.Full:
            pass


def gen_sample(path, frames):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=30",
         "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast",
         "-profile:v", "main", "-g", "30", "-bf", "0", "-pix_fmt", "yuv420p",
         "-b:v", "2500000", "-f", "h264", path], check=True)
    return open(path, "rb").read()


def bench_old(payload, w, h, frames):
    """旧链路：ffmpeg 解出 MJPEG → PIL 解 JPEG + 镜像 + 缩放到目标尺寸 + np.asarray。"""
    import io
    import numpy as np
    from PIL import Image, ImageOps
    ff = h264in.ffmpeg_path()
    cmd = [ff, "-hide_banner", "-loglevel", "error",
           "-flags", "low_delay", "-probesize", "32", "-analyzeduration", "0",
           "-f", "h264", "-i", "pipe:0", "-an", "-f", "image2pipe", "-vcodec", "mjpeg",
           "-q:v", "4", "-threads", "2", "pipe:1"]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, bufsize=0)

    def writer():
        p.stdin.write(payload)
        p.stdin.close()

    threading.Thread(target=writer, daemon=True).start()
    sent = [0]
    cpu0 = time.process_time()
    t0 = time.perf_counter()
    buf = bytearray()
    out = p.stdout
    while sent[0] < frames:
        chunk = out.read(1 << 16)
        if not chunk:
            break
        buf.extend(chunk)
        while sent[0] < frames:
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
            jpeg = bytes(buf[i:j + 2])
            del buf[:j + 2]
            im = Image.open(io.BytesIO(jpeg)).convert("RGB")
            im = ImageOps.mirror(im)
            im = _fit_letterbox(im, w, h)
            arr = np.asarray(im, dtype=np.uint8)
            _ = arr  # 等价于 cam.send(arr)
            sent[0] += 1
    dt = time.perf_counter() - t0
    cpu = time.process_time() - cpu0
    try:
        p.kill()
    except Exception:
        pass
    return dt, cpu, sent[0]


def bench_new(payload, w, h, frames):
    """新链路：RawFeed（ffmpeg 解码 + 缩放 + 补边 + 镜像 → RGB24）→ np.frombuffer 直接发送。"""
    import numpy as np
    hub = StubHub()
    rf = h264in.RawFeed(hub, None, (w, h), False)
    if not rf.start():
        raise RuntimeError(rf.error)
    sent = [0]
    cpu0 = time.process_time()
    t0 = time.perf_counter()
    # 写入 4KB 分片并消费输出
    def writer():
        step = 4096
        for i in range(0, len(payload), step):
            rf.feed(payload[i:i + step])

    threading.Thread(target=writer, daemon=True).start()
    while sent[0] < frames:
        try:
            data, ww, hh = hub.q.get(timeout=10)
        except queue.Empty:
            break
        arr = np.frombuffer(data, dtype=np.uint8).reshape(hh, ww, 3)
        _ = arr  # 等价于 cam.send(arr)
        sent[0] += 1
    dt = time.perf_counter() - t0
    cpu = time.process_time() - cpu0
    rf.close()
    return dt, cpu, sent[0]


def main():
    size = sys.argv[1] if len(sys.argv) > 1 else "1080x1920"
    w, h = (int(x) for x in size.lower().split("x"))
    frames = int(sys.argv[2]) if len(sys.argv) > 2 else 90
    tmp = tempfile.mkdtemp(prefix="phonecam_bench_")
    path = os.path.join(tmp, "sample.h264")
    payload = gen_sample(path, frames + 15)   # 多编 15 帧，保证两条管线都能取满 frames 帧
    print("样本：720x1280@30  H.264  %d 帧  %.1f KB → 目标输出 %dx%d" % (len(payload) // 1024, frames, w, h), flush=True)

    rows = []
    for name, fn in (("旧：MJPEG + PIL 解码/缩放", bench_old), ("新：ffmpeg 直通 RGB", bench_new)):
        dt, cpu, n = fn(payload, w, h, frames)
        fps = n / dt if dt else 0
        rows.append((name, n, dt, fps, cpu / max(1, n) * 1000))
        print("  %-26s %3d 帧  %5.2fs  吞吐 %6.1f fps  Python CPU %5.1f ms/帧" % (name, n, dt, fps, cpu / max(1, n) * 1000), flush=True)

    old, new = rows[0], rows[1]
    if old[3] > 0 and new[3] > 0:
        print("  → 吞吐提升 %.1f×，Python CPU 每帧减少 %.1f ms" % (new[3] / old[3], old[4] - new[4]))
    try:
        os.remove(path)
        os.rmdir(tmp)
    except Exception:
        pass


if __name__ == "__main__":
    main()
